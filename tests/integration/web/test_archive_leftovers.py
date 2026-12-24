"""Files that a deletion left behind, on a server that starts and on one that runs.

A deleted session leaves a note in the shared folder until its files are gone.
A server clears such notes when it starts and in every periodic pass. One note
it cannot read, or cannot clear, stays where it is and holds up nothing else.
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from structlog.testing import capture_logs

from elspeth.web import app as app_module
from elspeth.web.process_watchdog_codec import RecoveryReason
from elspeth.web.sessions import archive_quarantine as quarantine
from elspeth.web.sessions import service as service_module
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers import recovered_run_app
from tests.helpers.recovered_run_app import recovery_app
from tests.unit.web.coordination.test_ended_run_leases import damage_the_record

# The unreadable one sorts first, so that it is met before the good one.
_UNREADABLE = UUID("11111111-1111-4111-8111-111111111111")
_GOOD = UUID("99999999-9999-4999-8999-999999999999")
_OPERATION = UUID("22222222-2222-4c22-8d22-222222222222")


def _leave_behind(data_dir: Path, session_id: UUID) -> quarantine.ArchiveQuarantinePaths:
    """What a deletion leaves when its server ends after the session is gone and before its files are."""
    identity = quarantine.ArchiveQuarantineIdentity(session_id, _OPERATION, 7)
    canonical = data_dir / "blobs" / str(session_id)
    canonical.mkdir(parents=True)
    (canonical / "input.csv").write_bytes(b"x\n1\n")
    quarantine.prepare_archive_quarantine(data_dir, identity, source_present=True)
    quarantine.stage_archive_quarantine(data_dir, identity, canonical)
    return quarantine.archive_quarantine_paths(data_dir, identity)


def _damage(paths: quarantine.ArchiveQuarantinePaths) -> None:
    paths.manifest.write_bytes(b"{")


async def client_of_a_new_user(app: FastAPI) -> httpx.AsyncClient:
    provider = app.state.auth_provider
    provider.create_user(recovered_run_app._USER, recovered_run_app._PASSWORD, "Recovery User")
    token = await recovered_run_app._token(app)
    principal = await provider.authenticate(token)
    with app.state.session_engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id=principal.user_id)
    return recovered_run_app._client(app, token)


@pytest.fixture
def data_dir(tmp_path: Path) -> Iterator[Path]:
    for name in ("blobs", "outputs", "runs"):
        (tmp_path / name).mkdir()
    yield tmp_path


@pytest.mark.asyncio
async def test_a_note_that_cannot_be_read_lets_the_server_start_and_the_others_be_cleared(data_dir: Path) -> None:
    unreadable, good = _leave_behind(data_dir, _UNREADABLE), _leave_behind(data_dir, _GOOD)
    _damage(unreadable)
    app = recovery_app(data_dir)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            async with await client_of_a_new_user(app) as client:
                created = await client.post("/api/sessions", json={"title": "still served"})
                assert created.status_code == 201, created.text
                assert (await client.get(f"/api/sessions/{created.json()['id']}")).status_code == 200
            assert not good.session_dir.exists()
    # Nothing of the unreadable one is touched.
    assert unreadable.manifest.read_bytes() == b"{"
    assert unreadable.payload.is_dir()
    kept = [entry for entry in logs if entry["event"] == "session_archive_leftover_kept"]
    assert [(entry["session_id"], entry["error_type"], entry["leftovers_kept"]) for entry in kept] == [
        (str(_UNREADABLE), "ArchiveQuarantineIntegrityError", 1)
    ]


@pytest.mark.asyncio
async def test_a_leftover_of_a_session_whose_lease_record_is_damaged_is_left_alone(data_dir: Path) -> None:
    first = recovery_app(data_dir)
    async with first.router.lifespan_context(first), await client_of_a_new_user(first) as client:
        session_id = (await client.post("/api/sessions", json={"title": "damaged"})).json()["id"]
    kept, good = _leave_behind(data_dir, UUID(session_id)), _leave_behind(data_dir, _GOOD)
    second = recovery_app(data_dir)
    damage_the_record(second.state.session_engine, session_id)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            assert not good.session_dir.exists()
    assert kept.manifest.is_file() and kept.payload.is_dir()
    assert [(entry["session_id"], entry["error_type"]) for entry in logs if entry["event"] == "session_archive_leftover_kept"] == [
        (session_id, "SessionOperationRecordDamagedError")
    ]


@pytest.mark.asyncio
async def test_an_entry_that_names_no_session_is_left_alone_and_holds_up_nothing(data_dir: Path) -> None:
    """A person's file, a file system's own file, and the records of a release that this one does not know."""
    good = _leave_behind(data_dir, _GOOD)
    strays = [good.version_dir / "0-notes of a person.txt", good.version_dir.parent / ".nfs0001"]
    for stray in strays:
        stray.write_bytes(b"not ours")
    (good.version_dir.parent / "v2").mkdir()
    strays.append(good.version_dir.parent / "v2" / "record")
    strays[-1].write_bytes(b"not ours")
    app = recovery_app(data_dir)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            assert not good.session_dir.exists()
            async with await client_of_a_new_user(app) as client:
                session_id = (await client.post("/api/sessions", json={"title": "deleted"})).json()["id"]
                deleted = await client.delete(f"/api/sessions/{session_id}")
                assert deleted.status_code == 204, deleted.text
    assert [stray.read_bytes() for stray in strays] == [b"not ours"] * 3
    unknown = [entry for entry in logs if entry["event"] == "session_archive_folder_unknown_entries"]
    assert [entry["entries"] for entry in unknown] == [3]
    assert "notes of a person" not in str(logs)


@pytest.mark.asyncio
async def test_a_leftover_that_can_never_be_cleared_ends_no_server_and_is_reported_once(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More passes than were once forgiven; the good leftover that appears later is cleared, and so is the stuck one in the end."""
    stuck = _leave_behind(data_dir, _UNREADABLE)
    real_purge = service_module.purge_archive_quarantine
    refuses = True

    def purge(root: Path, identity: quarantine.ArchiveQuarantineIdentity, canonical: Path) -> None:
        if refuses and identity.session_id == _UNREADABLE:
            raise PermissionError(errno.EACCES, "private archive path", str(canonical))
        real_purge(root, identity, canonical)

    monkeypatch.setattr(service_module, "purge_archive_quarantine", purge)
    passes = 0
    real_pass = app_module.RunRecoveryCoordinator.recover
    periodic = app_module._periodic_orphan_cleanup

    async def counted(coordinator: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal passes
        result = await real_pass(coordinator, *args, **kwargs)
        passes += 1
        return result

    async def often(*args: Any, **kwargs: Any) -> None:
        await periodic(*args, **{**kwargs, "interval_seconds": 0.1})

    monkeypatch.setattr(app_module.RunRecoveryCoordinator, "recover", counted)
    monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)
    app = recovery_app(data_dir)

    async def more_passes(count: int) -> None:
        watchdog = app.state.process_watchdog
        assert isinstance(watchdog, OwnedTestProcessWatchdog)
        until = passes + count
        async with asyncio.timeout(60):
            while passes < until:
                assert RecoveryReason.REQUIRED_WORKER_LOST not in watchdog.reasons, "the sweep ended and took the server with it"
                await asyncio.sleep(0.05)

    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            await more_passes(3)
            good = _leave_behind(data_dir, _GOOD)
            await more_passes(6)
            assert not good.session_dir.exists()
            assert stuck.manifest.is_file()
            refuses = False
            await more_passes(2)
            assert not stuck.session_dir.exists()
    told = [(entry["event"], entry["session_id"]) for entry in logs if entry["event"].startswith("session_archive_leftover_")]
    assert told == [("session_archive_leftover_kept", str(_UNREADABLE)), ("session_archive_leftover_settled", str(_UNREADABLE))]
    assert "private archive path" not in str(logs)
