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

from elspeth.web.app import create_app
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.service import inline_custody_staging_path
from elspeth.web.config import WebSettings
from elspeth.web.sessions import archive_quarantine as quarantine
from elspeth.web.sessions import service as service_module
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _TEST_AUTHED_USER_ID, _lifespan_test_client
from tests.unit.web._sync_asgi_client import SyncASGITestClient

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
    else:
        (leftover / "not-an-operation").mkdir()


def _events(logs: list[Any], event: str) -> list[dict[str, Any]]:
    return [{key: value for key, value in entry.items() if key != "event"} for entry in logs if entry["event"] == event]


def _kept(logs: list[Any], event: str) -> list[tuple[str | None, str]]:
    return [(entry["session_id"], entry["error_type"]) for entry in _events(logs, event)]


@pytest.mark.parametrize("kind", ["foreign file", "operation name"])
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
        assert _kept(logs, "session_archive_leftover_kept") == [(str(damaged), "ArchiveQuarantineIntegrityError")]
        assert str(tmp_path) not in str(_events(logs, "session_archive_leftover_kept"))
        # Its own obligation still refuses, and the pass counts only what it retired.
        with pytest.raises(quarantine.ArchiveQuarantineIntegrityError):
            quarantine.list_archive_quarantine_manifests(tmp_path, damaged)
        assert client.get(f"/api/sessions/{damaged}").status_code == 404
        assert asyncio.run(client.app.state.session_service.reconcile_consumed_archives()) == 0
        assert _bytes_under(leftovers[damaged]) == kept
        # The second pass met the same cause and does not say it again.
        assert len(_events(logs, "session_archive_leftover_kept")) == 1


def test_an_entry_in_another_spelling_stays_after_its_session_is_deleted_and_is_counted(tmp_path: Path) -> None:
    """It names no session of this release, so it neither refuses that deletion nor is taken for a part of it."""
    with _served(tmp_path) as client:
        session_id, _blob_id, _storage = _uploaded(client)
        odd = tmp_path / ".archive_quarantine" / "v1" / session_id.hex
        odd.mkdir(parents=True)
        (odd / "evidence").write_bytes(b"preserve")

        with capture_logs() as logs:
            assert client.delete(f"/api/sessions/{session_id}").status_code == 204
            assert client.get(f"/api/sessions/{session_id}").status_code == 404
            assert not (tmp_path / "blobs" / str(session_id)).exists()
            asyncio.run(client.app.state.session_service.reconcile_consumed_archives())
        assert _bytes_under(odd) == {"evidence": b"preserve"}
        assert _events(logs, "session_archive_folder_unknown_entries") == [{"entries": 1, "log_level": "warning"}]

    with capture_logs() as logs, _served(tmp_path):
        assert _bytes_under(odd) == {"evidence": b"preserve"}
    assert _events(logs, "session_archive_folder_unknown_entries") == [{"entries": 1, "log_level": "warning"}]
    assert _events(logs, "session_archive_leftover_kept") == []
    assert odd.name not in str(logs)


def test_start_keeps_a_file_in_the_place_of_a_session_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _served(tmp_path) as client:
        _session_id, leftover = _consumed_leftover(client, monkeypatch)
        live, _blob_id, _storage = _uploaded(client)
    absent = uuid4()
    odd = leftover.parent / str(absent)
    odd.write_bytes(b"preserve")

    with capture_logs() as logs, _served(tmp_path) as client:
        assert not leftover.exists()
        # The entry is not another session's: that one can still be deleted.
        assert client.delete(f"/api/sessions/{live}").status_code == 204

    assert odd.read_bytes() == b"preserve"
    assert _kept(logs, "session_archive_leftover_kept") == [(str(absent), "ArchiveQuarantineCollisionError")]


@pytest.mark.parametrize("kind", ["stage name", "session link"])
def test_start_keeps_a_damaged_inline_stage_and_settles_the_others(tmp_path: Path, kind: str) -> None:
    with _served(tmp_path) as client:
        uploads = sorted((_uploaded(client) for _ in range(3)), key=lambda upload: str(upload[0]))
    # Each server stopped between the commit of the row and the publication of its bytes.
    for _session_id, _blob_id, storage in uploads:
        storage.rename(inline_custody_staging_path(storage))
    damaged, blob_id, storage = uploads[1]
    stage = inline_custody_staging_path(storage)
    if kind == "stage name":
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

    assert _kept(logs, "session_upload_leftover_kept") == [(str(damaged), "AuditIntegrityError")]
    assert not storage.exists()
    assert stage.read_bytes() == _CONTENT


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

    assert _kept(logs, "session_upload_leftover_kept") == [(None, "AuditIntegrityError")]


@pytest.mark.parametrize("surface", ["manifest", "inline stage"])
def test_bytes_the_storage_does_not_return_are_kept_and_settled_by_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    with _served(tmp_path) as client:
        if surface == "manifest":
            session_id, leftover = _consumed_leftover(client, monkeypatch)
            (operation,) = leftover.iterdir()
            unreadable = operation / "manifest.json"
        else:
            session_id, _blob_id, storage = _uploaded(client)
            unreadable = inline_custody_staging_path(storage)
            storage.rename(unreadable)
    real_open = quarantine.os.open

    def failing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == unreadable.name:
            raise OSError(errno.EIO, "input/output error")
        return real_open(path, flags, *args, **kwargs)

    event = "session_archive_leftover_kept" if surface == "manifest" else "session_upload_leftover_kept"
    before = unreadable.read_bytes()
    with monkeypatch.context() as broken, capture_logs() as logs:
        broken.setattr(quarantine.os, "open", failing_open)
        with _served(tmp_path) as client:
            assert client.get("/api/sessions").status_code == 200
    assert [named for named, _error_type in _kept(logs, event)] == [str(session_id)]
    assert unreadable.read_bytes() == before

    with capture_logs() as logs, _served(tmp_path):
        assert not unreadable.exists()
        assert surface == "manifest" or storage.read_bytes() == _CONTENT
    assert _kept(logs, event) == []
