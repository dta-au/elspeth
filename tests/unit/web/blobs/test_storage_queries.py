"""Blob operations keep their cleanup records when storage cannot be inspected."""

import ast
import asyncio
import errno
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from elspeth.web.blobs import service as svc
from elspeth.web.sessions.models import blob_deletion_cleanups_table as plans
from elspeth.web.sessions.models import blobs_table as blobs
from tests.helpers.storage_queries import fail_stat_once
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.blobs import test_routes as routes

_DATA = b"a,b\n1,2\n"


def _state(service: svc.BlobServiceImpl, identity: str) -> tuple[str | None, str | None]:
    with service._engine.connect() as conn:
        row = conn.execute(select(blobs.c.status).where(blobs.c.id == identity)).scalar_one_or_none()
        plan = conn.execute(select(plans.c.phase).where(plans.c.blob_id == identity)).scalar_one_or_none()
        return row, plan


@pytest.mark.parametrize("fault", ["none", "query", "unlink", "retry_query", "canonical", "operation_temp", "atomic_temp"])
def test_delete_finishes_purge_only_after_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    app, _, service = routes._make_app(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    sid = routes._create_session(client)
    identity = routes._upload_blob(client, sid, _DATA)["id"]
    url = f"/api/sessions/{sid}/blobs/{identity}"
    assert client.get(url + "/content").content == _DATA
    purge = service._purge_blob_deletion_plan
    attempts: list[Path] = []
    hits: list[list[Path]] = []
    errors: list[OSError] = []

    def inject(*, context, plan):
        storage, parked, temp = service._validated_blob_deletion_paths(plan)
        assert parked.read_bytes() == _DATA
        attempts.append(parked)
        with monkeypatch.context() as patch:
            inquiries = {
                "canonical": storage,
                "operation_temp": temp,
                "atomic_temp": storage.with_name(f".{storage.name}.custody.tmp"),
                "query": parked,
            }
            if fault in inquiries or (fault == "retry_query" and len(attempts) == 2):
                hits.append(fail_stat_once(patch, inquiries.get(fault, parked)))
            elif fault in ("unlink", "retry_query"):
                unlink = Path.unlink

                def refuse(path, *args, **kwargs):
                    if path == parked:
                        raise OSError(errno.EIO, "unlink failed", str(path))
                    return unlink(path, *args, **kwargs)

                patch.setattr(Path, "unlink", refuse)
            try:
                purge(context=context, plan=plan)
            except OSError as exc:
                errors.append(exc)
                raise

    monkeypatch.setattr(service, "_purge_blob_deletion_plan", inject)
    if fault == "retry_query":
        assert client.delete(url).status_code >= 500
        assert _state(service, identity) == (None, "purge_pending")
    response = client.delete(url)
    parked = attempts[-1]
    if fault == "none":
        assert response.status_code == 204
        assert _state(service, identity) == (None, None)
        assert not parked.exists()
    else:
        assert response.status_code >= 500
        assert _state(service, identity) == (None, "purge_pending")
        assert parked.read_bytes() == _DATA
        assert errors[-1].errno == errno.EIO
        if fault != "unlink":
            ((target,),) = hits
            assert target.name in str(errors[-1])
    app.state.blob_service = svc.BlobServiceImpl(service._engine, tmp_path)
    assert client.delete(url).status_code == 204
    assert _state(service, identity) == (None, None)
    assert not parked.exists()
    assert client.get(url + "/content").status_code == 404


def test_upload_cleanup_keeps_pending_owner_and_first_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, service = routes._make_app(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    sid = routes._create_session(client)
    write = svc._atomic_write_blob
    primary = OSError(errno.EIO, "write acknowledgement lost")
    observed = []

    def interrupted(storage, *args, **kwargs):
        write(storage, *args, **kwargs)
        observed.append((storage, fail_stat_once(monkeypatch, storage)))
        raise primary

    monkeypatch.setattr(svc, "_atomic_write_blob", interrupted)
    result = client.post(f"/api/sessions/{sid}/blobs", files={"file": ("data.csv", _DATA, "text/csv")})
    ((storage, hits),) = observed
    assert result.status_code >= 400 and hits == [storage]
    assert _state(service, storage.name.split("_")[0]) == ("pending", None)
    assert storage.read_bytes() == _DATA
    assert isinstance(primary.__cause__, OSError) and primary.__cause__.filename == str(storage)


def test_failed_fork_keeps_child_if_cleanup_cannot_inspect_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.web.sessions import test_fork as fork

    app, sessions, service = fork._make_fork_app(tmp_path)

    async def prepare():
        session = await sessions.create_session("alice", "Original", "local")
        source = await fork.create_blob_under_fence(sessions, service, session.id, "data.csv", _DATA, "text/csv")
        msg = await sessions.add_message(session.id, "user", "Go", writer_principal="route_user_message")
        return session, source, msg

    session, source, msg = asyncio.run(prepare())
    copy = service.copy_blobs_for_fork
    stage = svc._stage_blob_deletion
    hits: list[list[Path]] = []
    copied: list[Path] = []

    async def interrupted(*args, **kwargs):
        result = await copy(*args, **kwargs)
        copied.append(Path(result[source.id].storage_path))
        raise OSError(errno.EIO, "interrupted after child publication")

    def inject(storage):
        assert [storage] == copied
        with monkeypatch.context() as patch:
            hits.append(fail_stat_once(patch, storage))
            return stage(storage)

    monkeypatch.setattr(service, "copy_blobs_for_fork", interrupted)
    monkeypatch.setattr(svc, "_stage_blob_deletion", inject)
    response = TestClient(app, raise_server_exceptions=False).post(
        f"/api/sessions/{session.id}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(msg.id), "new_message_content": "Edited"},
    )
    (storage,) = copied
    assert hits == [[storage]] and response.status_code >= 400
    assert Path(source.storage_path).read_bytes() == _DATA
    assert storage.read_bytes() == _DATA
    assert _state(service, storage.name.split("_")[0]) == ("ready", None)


@pytest.mark.parametrize("query", ["canonical", "parked"])
def test_fork_rollback_keeps_both_copies_and_reports_failed_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    storage = tmp_path / f"{uuid4()}_data.csv"
    svc._atomic_write_blob(storage, _DATA)
    stage = svc._stage_blob_deletion(storage)
    assert stage.tombstone is not None
    svc._atomic_write_blob(storage, b"replacement")
    target = storage if query == "canonical" else stage.tombstone
    primary = OSError(errno.EIO, "commit failed")
    with monkeypatch.context() as patch:
        hits = fail_stat_once(patch, target)
        svc._restore_staged_blob_deletion(stage, primary)
    assert hits == [target]
    assert storage.read_bytes() == b"replacement"
    assert stage.tombstone.read_bytes() == _DATA
    assert any("inspection failed" in note and str(target) in note for note in primary.__notes__)


@pytest.mark.parametrize("stage", ["initial", "rollback", "reconcile"])
def test_interrupted_delete_preserves_bytes_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    app, _, service = routes._make_app(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    sid = routes._create_session(client)
    identity = routes._upload_blob(client, sid, _DATA)["id"]
    url = f"/api/sessions/{sid}/blobs/{identity}"
    with service._engine.connect() as conn:
        storage = Path(conn.execute(select(blobs.c.storage_path).where(blobs.c.id == identity)).scalar_one())
    hits: list[list[Path]] = []
    returned = []
    primary = OSError(errno.EIO, "staging interrupted")
    with monkeypatch.context() as patch:
        if stage == "initial":
            observe = service._observe_blob_deletion_content

            def inject(record):
                with monkeypatch.context() as query:
                    hits.append(fail_stat_once(query, storage.parent.parent))
                    value = observe(record)
                    returned.append(value)
                    return value

            patch.setattr(service, "_observe_blob_deletion_content", inject)
        elif stage == "rollback":
            sync = svc._fsync_parent_directory

            def interrupted(path):
                parked = list(storage.parent.glob(f".{identity}.delete-*"))
                if parked and not hits:
                    hits.append(fail_stat_once(patch, parked[0]))
                    raise primary
                return sync(path)

            patch.setattr(svc, "_fsync_parent_directory", interrupted)
        else:

            def cut(**kwargs):
                raise OSError(errno.EIO, "crash before purge")

            patch.setattr(service, "_purge_blob_deletion_plan", cut)
        result = client.delete(url)
    if stage == "reconcile":
        assert result.status_code >= 500 and _state(service, identity) == (None, "purge_pending")
        (parked,) = storage.parent.glob(f".{identity}.delete-*")
        app.state.blob_service = svc.BlobServiceImpl(service._engine, tmp_path)
        with monkeypatch.context() as patch:
            hits.append(fail_stat_once(patch, parked))
            result = client.post(f"/api/sessions/{sid}/blobs", files={"file": ("next.csv", _DATA, "text/csv")})
    assert len(hits) == len(hits[0]) == 1 and result.status_code >= 400
    (remaining,) = storage.parent.iterdir()
    assert remaining.read_bytes() == _DATA
    if stage == "initial":
        assert _state(service, identity) == ("ready", None) and returned == [] and remaining == storage
    elif stage == "rollback":
        assert _state(service, identity) == ("ready", "intent")
        assert isinstance(primary.__cause__, OSError) and primary.__cause__.filename == str(remaining)
    else:
        assert _state(service, identity) == (None, "purge_pending") and remaining == parked
    assert client.delete(url).status_code == 204
    assert _state(service, identity) == (None, None)
    assert not list(storage.parent.iterdir())


@pytest.mark.parametrize("probe", [False, True], ids=["clean", "root_eio"])
def test_abandoned_upload_retirement_requires_storage_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: bool) -> None:
    app, _, service = routes._make_app(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    sid = routes._create_session(client)
    url = f"/api/sessions/{sid}/blobs"
    written: list[Path] = []
    write = svc._atomic_write_blob
    unlink = Path.unlink

    def interrupted(storage, *args, **kwargs):
        write(storage, *args, **kwargs)
        written.append(storage)
        raise OSError(errno.EIO, "interrupted after publish")

    def busy(path, *args, **kwargs):
        if path in written:
            raise OSError(errno.EIO, "cleanup incomplete", str(path))
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(svc, "_atomic_write_blob", interrupted)
        patch.setattr(Path, "unlink", busy)
        assert client.post(url, files={"file": ("lost.csv", _DATA, "text/csv")}).status_code >= 400
    (storage,) = written
    identity = storage.name.split("_")[0]
    assert _state(service, identity) == ("pending", None) and storage.read_bytes() == _DATA
    restarted = svc.BlobServiceImpl(service._engine, tmp_path)
    app.state.blob_service = restarted
    if probe:
        recover = restarted._reconcile_abandoned_creations_locked
        hits: list[list[Path]] = []

        def inspect(context):
            with monkeypatch.context() as patch:
                hits.append(fail_stat_once(patch, storage.parent.parent))
                return recover(context)

        with monkeypatch.context() as patch:
            patch.setattr(restarted, "_reconcile_abandoned_creations_locked", inspect)
            response = client.post(url, files={"file": ("next.csv", _DATA, "text/csv")})
        assert hits == [[storage.parent.parent]]
        assert response.status_code >= 400 and _state(service, identity) == ("pending", None)
        assert storage.read_bytes() == _DATA
    routes._upload_blob(client, sid, _DATA, filename="fresh.csv")
    assert _state(service, identity) == (None, None) and not storage.exists()


def test_the_blob_service_never_takes_a_failed_query_for_an_absent_file() -> None:
    tree = ast.parse(Path(svc.__file__).read_text(encoding="utf-8"))
    asked = {"exists", "is_file", "lexists"}
    assert [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr in asked] == []
