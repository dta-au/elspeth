"""Files that a server lost in the middle of an upload left behind, on the next server's start.

The start settles them by the stored row of the file. One session whose files
and rows do not fit each other keeps them as they are, and nothing else waits.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from structlog.testing import capture_logs

from elspeth.web.blobs import service as blobs
from elspeth.web.sessions.models import blobs_table
from tests.helpers import recovered_run_app
from tests.helpers.recovered_run_app import recovery_app
from tests.integration.web.test_archive_leftovers import client_of_a_new_user

_CONTENT = b"kept bytes"


def _staged(storage: Path) -> Path:
    """The file as its upload left it: written beside its place, not yet moved there."""
    staging = blobs.inline_custody_staging_path(storage)
    storage.rename(staging)
    return staging


def _other_path(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _staged(storage)
    with app.state.session_engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.storage_path == str(storage)).values(storage_path=f"{storage}.other"))


def _file_missing(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging = _staged(storage)
    staging.rename(staging.with_name(f".{staging.name}.custody.tmp"))


def _other_bytes(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _staged(storage).write_bytes(b"other bytes")


def _unreadable_row(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _staged(storage)
    with app.state.session_engine.begin() as conn:
        conn.exec_driver_sql("UPDATE blobs SET filename = CAST(x'ff' AS TEXT) WHERE storage_path = ?", (str(storage),))


def _no_file_name(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _staged(storage)
    with app.state.session_engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.storage_path == str(storage)).values(filename=".."))


def _folder_unreadable(app: FastAPI, storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _staged(storage)
    real_listdir, folder = os.listdir, os.stat(storage.parent).st_ino

    def listdir(path: Any = ".") -> list[str]:
        if isinstance(path, int) and os.fstat(path).st_ino == folder:
            raise OSError(errno.ESTALE, "private path")
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damage", "error_type", "answered"),
    [
        pytest.param(_other_path, "AuditIntegrityError", 200, id="the row names another file"),
        pytest.param(_file_missing, "BlobContentMissingError", 500, id="the file is missing"),
        pytest.param(_other_bytes, "BlobContentMissingError", 500, id="the file holds other bytes"),
        pytest.param(_unreadable_row, "AuditIntegrityError", 503, id="the row cannot be read"),
        pytest.param(_no_file_name, "AuditIntegrityError", 200, id="the stored name can name no file"),
        pytest.param(_folder_unreadable, "OSError", 200, id="its folder cannot be read"),
    ],
)
async def test_one_sessions_upload_leftover_lets_the_server_start_and_the_others_be_settled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[FastAPI, Path, pytest.MonkeyPatch], None],
    error_type: str,
    answered: int,
) -> None:
    """The start changes nothing of the one it leaves. ``answered`` is what its own user is told: a file found by its content is served."""
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        uploads: list[tuple[str, str, Path]] = []
        async with await client_of_a_new_user(first) as client:
            for _ in range(3):
                session_id = (await client.post("/api/sessions", json={"title": "uploads"})).json()["id"]
                uploaded = await client.post(f"/api/sessions/{session_id}/blobs", files={"file": ("a.txt", _CONTENT, "text/plain")})
                assert uploaded.status_code == 201, uploaded.text
                blob_id = uploaded.json()["id"]
                with first.state.session_engine.connect() as conn:
                    stored = conn.execute(select(blobs_table.c.storage_path).where(blobs_table.c.id == blob_id)).scalar_one()
                uploads.append((session_id, blob_id, Path(stored)))
        # The damaged one is met between the two sound ones.
        uploads.sort()
        (_, _, before), (damaged_session, damaged_blob, damaged), (sound_session, sound_blob, after) = uploads
        _staged(before)
        _staged(after)
        damage(first, damaged, monkeypatch)
    # What an unfinished write left is no content, and is removed as before.
    unfinished = {entry.name for entry in damaged.parent.iterdir() if entry.name.endswith(".custody.tmp")}
    held = {entry.name: entry.read_bytes() for entry in damaged.parent.iterdir() if entry.name not in unfinished}

    second = recovery_app(tmp_path)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            assert (before.read_bytes(), after.read_bytes()) == (_CONTENT, _CONTENT)
            assert {entry.name: entry.read_bytes() for entry in damaged.parent.iterdir()} == held
            async with recovered_run_app._client(second, await recovered_run_app._token(second)) as client:
                sound = await client.get(f"/api/sessions/{sound_session}/blobs/{sound_blob}/content")
                assert (sound.status_code, sound.content) == (200, _CONTENT)
                own = await client.get(f"/api/sessions/{damaged_session}/blobs/{damaged_blob}/content")
                assert own.status_code == answered, own.text
                if answered == 200:
                    assert own.content == _CONTENT
    kept = [entry for entry in logs if entry["event"] == "session_upload_leftover_kept"]
    assert [(entry["session_id"], entry["error_type"], entry["leftovers_kept"]) for entry in kept] == [(damaged_session, error_type, 1)]
    assert "private path" not in str(logs)
