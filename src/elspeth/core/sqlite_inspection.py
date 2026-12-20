"""SQLite reads during a synchronous, externally locked deployment inspection.

SQLite can create WAL sidecars even with mode=ro. Only the deployment lock
can establish that a writable directory contains a static database. Never
ignore a WAL. It may contain the only copy of a committed transaction.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_static_files: ContextVar[set[Path] | None] = ContextVar("static_sqlite_inspection", default=None)


@contextmanager
def inspect_locked_files(files: tuple[Path, ...], *, exclusive: bool) -> Iterator[None]:
    """Scope static reads to enrolled files through the last connection close."""
    static: set[Path] = set()
    for path in files:
        if not path.is_file() or path.is_symlink():
            raise ValueError("Expected an existing SQLite database for inspection")
        wal = Path(f"{path}-wal")
        shm = Path(f"{path}-shm")
        if wal.is_file() and shm.is_file():
            continue
        # Refuse an incomplete sidecar set rather than creating a missing
        # file. A rollback-journal database uses neither WAL sidecar.
        if wal.exists() or shm.exists() or Path(f"{path}-journal").exists():
            raise ValueError("SQLite inspection requires a consistent sidecar set")
        if exclusive:
            static.add(path)
        else:
            with path.open("rb") as stream:
                header = stream.read(20)
            if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
                raise ValueError("SQLite inspection requires live WAL sidecars or an idle deployment")
    token = _static_files.set(static)
    try:
        yield
    finally:
        static.clear()  # invalidate any context copied while the lock was held
        _static_files.reset(token)


def static_sqlite_read(path: Path) -> bool:
    """Use only when opening a read-only connection inside the inspection."""
    static = _static_files.get()
    if not static or path.resolve() not in static:
        return False
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Unexpected SQLite sidecars during offline inspection")
    return True
