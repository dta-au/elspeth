"""A damaged leftover on disk costs its own session, never the server start or another session."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from pydantic import SecretBytes
from structlog.testing import capture_logs

from elspeth.web.app import _periodic_orphan_cleanup, create_app
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.service import inline_custody_staging_path
from elspeth.web.config import WebSettings
from elspeth.web.sessions import archive_quarantine as quarantine
from elspeth.web.sessions import service as service_module
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _TEST_AUTHED_USER_ID, _lifespan_test_client
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.test_app import _RecordingExecutionService

_CONTENT = b"x\n1\n"


def _app(data_dir: Path) -> FastAPI:
    settings = WebSettings(
        data_dir=data_dir,
        landscape_url=f"sqlite:///{data_dir}/runs/audit.db",
        payload_store_path=data_dir / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_planner_max_request_bytes=1_000_000,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        composer_boot_probe_enabled=False,
    )
    app = create_app(settings=settings)
    wire_test_pipeline_user_authority(
        app, identity_id=_TEST_AUTHED_USER_ID, provider=settings.auth_provider, engine=app.state.session_engine
    )
    identity = UserIdentity(user_id=_TEST_AUTHED_USER_ID, username=_TEST_AUTHED_USER_ID)

    async def current_user() -> UserIdentity:
        return identity

    app.dependency_overrides[get_current_user] = current_user
    return app


@contextmanager
def _served(data_dir: Path) -> Iterator[SyncASGITestClient]:
    """The real application, started and stopped through its own lifespan."""
    app = _app(data_dir)
    with (
        _lifespan_test_client(app) as raising,
        SyncASGITestClient(raising.app, raise_server_exceptions=False, transport_app=raising._app) as view,
    ):
        yield view


def _uploaded(client: SyncASGITestClient) -> tuple[UUID, UUID, Path]:
    created = client.post("/api/sessions", json={"title": "Evidence"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    uploaded = client.post(f"/api/sessions/{session_id}/blobs", files={"file": ("source.csv", _CONTENT, "text/csv")})
    assert uploaded.status_code == 201, uploaded.text
    blob_id = UUID(uploaded.json()["id"])
    (storage,) = (client.app.state.settings.data_dir.resolve() / "blobs" / str(session_id)).glob(f"{blob_id}_*")
    return session_id, blob_id, storage


def _consumed_leftover(client: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch) -> tuple[UUID, Path]:
    """A session whose deletion committed and whose files the storage did not let go."""
    session_id, _blob_id, _storage = _uploaded(client)

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EACCES, "mount unavailable")

    with monkeypatch.context() as stopped:
        stopped.setattr(service_module, "purge_archive_quarantine", unavailable)
        with pytest.raises(service_module.QuarantineCleanupError):
            asyncio.run(client.app.state.session_service.archive_session(session_id))
    leftover = client.app.state.settings.data_dir / ".archive_quarantine" / "v1" / str(session_id)
    assert leftover.is_dir()
    return session_id, leftover


def _bytes_under(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _damage(leftover: Path, kind: str) -> None:
    (operation,) = leftover.iterdir()
    if kind == "foreign file":
        (operation / "unexpected.control").write_bytes(b"preserve")
    elif kind == "manifest":
        manifest = operation / "manifest.json"
        manifest.write_bytes(manifest.read_bytes()[:-10])
    else:
        (leftover / "not-an-operation").mkdir()


def _events(logs: list[Any], event: str) -> list[dict[str, Any]]:
    return [{key: value for key, value in entry.items() if key != "event"} for entry in logs if entry["event"] == event]


@pytest.mark.parametrize("kind", ["foreign file", "manifest", "operation name"])
def test_start_keeps_a_damaged_leftover_and_retires_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    with _served(tmp_path) as client:
        leftovers = dict(_consumed_leftover(client, monkeypatch) for _ in range(3))
    # The damaged one comes neither first nor last, so a sound one follows it.
    first, damaged, last = sorted(leftovers, key=str)
    _damage(leftovers[damaged], kind)
    kept = _bytes_under(leftovers[damaged])
    assert any(content == _CONTENT for content in kept.values())

    with capture_logs() as logs, _served(tmp_path) as client:
        assert client.get("/api/sessions").status_code == 200
        assert not leftovers[first].exists()
        assert not leftovers[last].exists()
        assert _bytes_under(leftovers[damaged]) == kept
        assert _events(logs, "session_archive_leftover_damaged") == [
            {"session_id": str(damaged), "error_type": "ArchiveQuarantineIntegrityError", "log_level": "error"}
        ]
        assert str(tmp_path) not in str(_events(logs, "session_archive_leftover_damaged"))
        # Its own obligation still refuses, and the pass counts only what it retired.
        with pytest.raises(quarantine.ArchiveQuarantineIntegrityError):
            quarantine.list_archive_quarantine_manifests(tmp_path, damaged)
        assert client.get(f"/api/sessions/{damaged}").status_code == 404
        assert asyncio.run(client.app.state.session_service.reconcile_consumed_archives()) == 0
        assert _bytes_under(leftovers[damaged]) == kept


@pytest.mark.parametrize("entry", ["not-a-session", "spelling", "file"])
def test_start_keeps_a_misnamed_entry_and_retires_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    with _served(tmp_path) as client:
        _session_id, leftover = _consumed_leftover(client, monkeypatch)
        live, _blob_id, _storage = _uploaded(client)
    absent = UUID("abcdefab-cdef-4abc-8def-abcdefabcdef")
    names = {"not-a-session": "not-a-session", "spelling": str(absent).upper(), "file": str(absent)}
    odd = leftover.parent / names[entry]
    if entry == "file":
        odd.write_bytes(b"preserve")
    else:
        odd.mkdir()
        (odd / "evidence").write_bytes(b"preserve")

    with capture_logs() as logs, _served(tmp_path) as client:
        assert not leftover.exists()
        # The entry is not another session's: that one can still be deleted.
        assert client.delete(f"/api/sessions/{live}").status_code == 204

    assert (odd if entry == "file" else odd / "evidence").read_bytes() == b"preserve"
    unassigned = _events(logs, "session_archive_leftover_unassigned")
    damaged = _events(logs, "session_archive_leftover_damaged")
    if entry == "not-a-session":
        assert (unassigned, damaged) == ([{"entries": 1, "log_level": "error"}], [])
    else:
        error_type = "ArchiveQuarantineCollisionError" if entry == "file" else "ArchiveQuarantineIntegrityError"
        assert (unassigned, damaged) == ([], [{"session_id": str(absent), "error_type": error_type, "log_level": "error"}])


@pytest.mark.asyncio
async def test_periodic_cleanup_reports_a_damaged_leftover_each_time_and_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def prepare() -> tuple[FastAPI, Path, UUID, Path]:
        with _served(tmp_path) as client:
            pair = dict(_consumed_leftover(client, monkeypatch) for _ in range(2))
        damaged, sound = sorted(pair, key=str)
        _damage(pair[damaged], "foreign file")
        return _app(tmp_path), pair[sound], damaged, pair[damaged]

    app, sound, damaged, leftover = await asyncio.to_thread(prepare)
    kept = _bytes_under(leftover)
    service = app.state.session_service
    passes: list[int] = []
    third = asyncio.Event()
    reconcile = service.reconcile_consumed_archives

    async def counted() -> int:
        if len(passes) == 2:
            third.set()
            await asyncio.Event().wait()
        passes.append(await reconcile())
        return passes[-1]

    monkeypatch.setattr(service, "reconcile_consumed_archives", counted)
    with capture_logs() as logs:
        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                service, _RecordingExecutionService(), build_sessions_telemetry(), interval_seconds=0, max_age_seconds=900
            )
        )
        reached = asyncio.create_task(third.wait())
        await asyncio.wait({task, reached}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        ended_early = task.done()
        for pending in (task, reached):
            pending.cancel()
        outcomes = await asyncio.gather(task, reached, return_exceptions=True)
    app.state.session_engine.dispose()

    assert not ended_early, outcomes
    assert passes == [1, 0]
    assert not sound.exists()
    assert _bytes_under(leftover) == kept
    report = {"session_id": str(damaged), "error_type": "ArchiveQuarantineIntegrityError", "log_level": "error"}
    assert _events(logs, "session_archive_leftover_damaged") == [report, report]


@pytest.mark.parametrize("kind", ["foreign bytes", "missing bytes", "stage name", "session link"])
def test_start_keeps_a_damaged_inline_stage_and_settles_the_others(tmp_path: Path, kind: str) -> None:
    with _served(tmp_path) as client:
        uploads = sorted((_uploaded(client) for _ in range(3)), key=lambda upload: str(upload[0]))
    # Each server stopped between the commit of the row and the publication of its bytes.
    for _session_id, _blob_id, storage in uploads:
        storage.rename(inline_custody_staging_path(storage))
    damaged, blob_id, storage = uploads[1]
    stage = inline_custody_staging_path(storage)
    kept = _CONTENT
    if kind == "foreign bytes":
        kept = b"not what the row records"
        stage.write_bytes(kept)
    elif kind == "missing bytes":
        stage.rename(stage.with_name(f".{stage.name}.custody.tmp"))
    elif kind == "stage name":
        stage = stage.rename(stage.with_name(".not-a-blob.inline-custody-staged"))
    else:
        outside = tmp_path / "outside"
        storage.parent.rename(outside)
        storage.parent.symlink_to(outside, target_is_directory=True)

    with capture_logs() as logs, _served(tmp_path) as client:
        for session_id, sound_blob, sound in (uploads[0], uploads[2]):
            assert sound.read_bytes() == _CONTENT
            assert not inline_custody_staging_path(sound).exists()
            assert client.get(f"/api/sessions/{session_id}/blobs/{sound_blob}/content").content == _CONTENT
        assert client.get(f"/api/sessions/{damaged}/blobs/{blob_id}/content").status_code >= 400

    error_type = "BlobContentMissingError" if kind in ("foreign bytes", "missing bytes") else "AuditIntegrityError"
    assert _events(logs, "session_inline_custody_damaged") == [{"session_id": str(damaged), "error_type": error_type, "log_level": "error"}]
    assert not storage.exists()
    if kind != "missing bytes":
        assert stage.read_bytes() == kept


def test_the_content_routes_refuse_what_the_start_left_in_place(tmp_path: Path) -> None:
    """The start goes on past a damaged session because no later read of its files answers with them."""
    other = b"x\n2\n"
    assert len(other) == len(_CONTENT)
    with _served(tmp_path) as client:
        damaged = {
            kind: _uploaded(client)
            for kind in ("other bytes", "linked session", "linked session, other bytes", "linked file", "linked file, other bytes")
        }
        sound = _uploaded(client)
    for kind, (session_id, _blob_id, storage) in damaged.items():
        if kind.startswith("linked"):
            kept = storage.parent if "session" in kind else storage
            outside = tmp_path / f"outside-{session_id}"
            kept.rename(outside)
            kept.symlink_to(outside, target_is_directory=outside.is_dir())
        if kind.endswith("other bytes"):
            storage.write_bytes(other)

    with _served(tmp_path) as client:
        answers = {
            (kind, route): client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/{route}")
            for kind, (session_id, blob_id, _storage) in (damaged | {"sound": sound}).items()
            for route in ("content", "preview")
        }
    for (kind, route), answer in answers.items():
        assert (answer.status_code == 200) == (kind == "sound"), (kind, route, answer.status_code)
        assert (answer.content == _CONTENT) == (kind == "sound")
        assert other not in answer.content


def test_start_reports_a_linked_entry_that_names_no_session(tmp_path: Path) -> None:
    blobs = tmp_path / "blobs"
    outside = tmp_path / "outside"
    outside.mkdir()
    blobs.mkdir()
    (blobs / f"{uuid4()}.parked").symlink_to(outside, target_is_directory=True)

    with capture_logs() as logs, _served(tmp_path) as client:
        assert client.get("/api/sessions").status_code == 200

    assert _events(logs, "session_inline_custody_damaged") == [
        {"session_id": None, "error_type": "AuditIntegrityError", "log_level": "error"}
    ]


@pytest.mark.parametrize("surface", ["manifest", "inline stage"])
def test_a_storage_failure_still_ends_the_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str) -> None:
    """Bytes that the storage does not return are no session's damage, whichever error carries the news."""
    with _served(tmp_path) as client:
        if surface == "manifest":
            _session_id, leftover = _consumed_leftover(client, monkeypatch)
            (operation,) = leftover.iterdir()
            unreadable = operation / "manifest.json"
        else:
            _session_id, _blob_id, storage = _uploaded(client)
            unreadable = inline_custody_staging_path(storage)
            storage.rename(unreadable)
    real_open = quarantine.os.open

    def failing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == unreadable.name:
            raise OSError(errno.EIO, "input/output error")
        return real_open(path, flags, *args, **kwargs)

    app = _app(tmp_path)
    before = unreadable.read_bytes()
    with monkeypatch.context() as broken:
        broken.setattr(quarantine.os, "open", failing_open)
        with pytest.raises(BaseException) as stopped, _lifespan_test_client(app):
            pytest.fail("the server must not start")
    chain: list[BaseException | None] = [stopped.value]
    while chain[-1] is not None:
        chain.append(chain[-1].__cause__ or chain[-1].__context__)
    assert any(isinstance(error, OSError) and error.errno == errno.EIO for error in chain)
    assert unreadable.read_bytes() == before
