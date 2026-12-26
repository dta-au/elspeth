"""Find a text in everything a run left on the disk."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


def files_holding(root: Path, text: str) -> set[str]:
    """Name each file below ``root`` that holds ``text``, by its first folder or its own name.

    A long value in a SQLite file is split over pages, so its tables are read
    as well as its bytes. A caller proves the search with a text it must find.
    """
    found = set()
    for path in (path for path in root.rglob("*") if path.is_file()):
        content = path.read_bytes()
        if content.startswith(b"SQLite format 3\0"):
            with closing(sqlite3.connect(path)) as db:
                content += "\n".join(db.iterdump()).encode()
        if text.encode() in content:
            found.add(path.relative_to(root).parts[0])
    return found
