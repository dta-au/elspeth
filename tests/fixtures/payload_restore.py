from __future__ import annotations

from pathlib import Path


def _preserve_sidecars(database: Path, destination: Path) -> None:
    # Even read-only admission of a WAL database may create these.
    destination.mkdir()
    for suffix in ("-wal", "-shm", "-journal"):
        path = Path(str(database) + suffix)
        if path.exists():
            path.rename(destination / path.name)
