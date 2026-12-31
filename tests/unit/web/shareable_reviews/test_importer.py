"""Import a shared pipeline and its frozen files into a new session.

Tom (``alice``) shares a link with import allowed; Chris (``bob``) imports it
through ``POST /api/sessions/shared/{token}/import``. Everything runs through
the real app: the share service, the payload store, the blob service, the
session service and the ordinary YAML seeder (the library-fork seam).
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi import FastAPI
from sqlalchemy import select
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.payload_ledger.grants import HeldShare
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.yaml_importer import MAX_RUNTIME_YAML_IMPORT_CHARS
from elspeth.web.config import WebSettings
from elspeth.web.plugin_policy.availability import RequestPluginSnapshotFactory
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.sessions import archive_quarantine
from elspeth.web.sessions.archive_quarantine import ArchiveQuarantineIdentity, ArchiveQuarantineIntegrityError
from elspeth.web.sessions.composer_app_services import composer_app_services
from elspeth.web.sessions.models import (
    blobs_table,
    sessions_table,
    shared_import_attempts_table,
    shared_import_files_table,
    shared_imports_table,
)
from elspeth.web.sessions.protocol import CompositionStateData, SessionNotFoundError
from elspeth.web.sessions.shared_imports import ImportRecord
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from elspeth.web.shareable_reviews import importer as importer_module
from elspeth.web.shareable_reviews.routes import create_shareable_reviews_router
from elspeth.web.shareable_reviews.signer import ShareTokenSigner
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.declared_order import OTHER_SCRIPTS, lost_orders, reversed_names
from tests.integration.web.conftest import _lifespan_test_client, _save_composition_state_with_compose_authority
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.routes.composer.test_protection_route_import import _runtime_yaml

_TOM = "alice"
_CHRIS = "bob"
_TEST_SHARE_SIGNING_KEY = b"\x00" * 32
# Carries a ``region`` column so the same file can also serve as the
# reference table (the one-file-bound-twice case).
_CSV_A = b"id,name,region\n1,Ada,North\n"
_CSV_REF = b"id,region\n1,North\n"
_DOC_B = b"first document\n"
_DOC_C = b"second document\n"
_INLINE_PATH = "node:lookup.options.tables.t.reference_content"
# The import refusal bodies the frontend's tests replay through the client parser.
_FRONTEND_REFUSAL_FIXTURE = Path(__file__).resolve().parents[4] / "src/elspeth/web/frontend/src/test/fixtures/shared-import-refusals.json"


@asynccontextmanager
async def _assert_no_loop_exception_events() -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    events: list[dict[str, Any]] = []

    def capture_exception(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        events.append(context)

    loop.set_exception_handler(capture_exception)
    try:
        yield
        for _ in range(5):
            await asyncio.sleep(0)
        assert events == []
    finally:
        loop.set_exception_handler(previous_handler)


@dataclass
class _Actor:
    identity_id: str = _TOM


@pytest.fixture
def actor() -> _Actor:
    return _Actor()


@pytest.fixture
def client(tmp_path: Path, actor: _Actor) -> Iterator[SyncASGITestClient]:
    from elspeth.web.app import create_app

    settings = WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=_TEST_SHARE_SIGNING_KEY,
        plugin_allowlist=("transform:passthrough", "source:blob_rows"),
    )
    app: FastAPI = create_app(settings=settings)
    for identity_id in (_TOM, _CHRIS):
        wire_test_pipeline_user_authority(
            app,
            identity_id=identity_id,
            provider=settings.auth_provider,
            engine=app.state.session_engine,
        )

    async def _current_user() -> UserIdentity:
        return UserIdentity(user_id=actor.identity_id, username=f"{actor.identity_id}-name")

    app.dependency_overrides[get_current_user] = _current_user
    with _lifespan_test_client(app) as test_client:
        yield test_client


# ── Tom's side: build and share a graph through the real routes ─────────


def _new_session(client: SyncASGITestClient, actor: _Actor, owner: str) -> UUID:
    actor.identity_id = owner
    created = client.post("/api/sessions", json={"title": "Tom's workspace"})
    assert created.status_code == 201, created.text
    return UUID(created.json()["id"])


def _upload(client: SyncASGITestClient, session_id: UUID, filename: str, content: bytes, mime: str) -> dict[str, Any]:
    uploaded = client.post(f"/api/sessions/{session_id}/blobs", files={"file": (filename, content, mime)})
    assert uploaded.status_code == 201, uploaded.text
    blob = uploaded.json()
    with client.app.state.session_engine.connect() as conn:
        blob["storage_path"] = conn.execute(select(blobs_table.c.storage_path).where(blobs_table.c.id == blob["id"])).scalar_one()
    return blob


def _save_state(client: SyncASGITestClient, session_id: UUID, state: dict[str, Any]) -> None:
    asyncio.run(
        _save_composition_state_with_compose_authority(
            client.app.state.session_service,
            session_id,
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=[],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )
    )


def _marker(blob: dict[str, Any]) -> dict[str, str]:
    return {"blob_ref": blob["id"], "mode": "inline_content", "sha256": blob["content_hash"]}


def _rows_entry(blob: dict[str, Any]) -> dict[str, Any]:
    return {
        "blob_id": blob["id"],
        "payload_ref": blob["content_hash"],
        "filename": blob["filename"],
        "mime_type": blob["mime_type"],
        "size_bytes": blob["size_bytes"],
    }


def _graph(
    client: SyncASGITestClient,
    session_id: UUID,
    *,
    name: str,
    csv_blob: dict[str, Any],
    reference_blob: dict[str, Any],
    row_blobs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A csv source + reference_join node, optionally with a blob_rows source."""
    outputs_dir = client.app.state.settings.data_dir / "outputs" / str(session_id)
    blobs_dir = client.app.state.settings.data_dir / "blobs" / str(session_id)
    sources: dict[str, Any] = {
        "customers": {
            "plugin": "csv",
            "on_success": "lookup_in",
            "on_validation_failure": "discard",
            "options": {"path": csv_blob["storage_path"], "blob_ref": csv_blob["id"], "schema": {"mode": "observed"}},
        }
    }
    outputs: list[dict[str, Any]] = [
        {
            "name": "main",
            "plugin": "json",
            "options": {"path": str(outputs_dir / "main.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
            "on_write_failure": "discard",
        }
    ]
    if row_blobs is not None:
        sources["docs"] = {
            "plugin": "blob_rows",
            "on_success": "docs_out",
            "on_validation_failure": "discard",
            "options": {"blobs": [_rows_entry(blob) for blob in row_blobs], "schema": {"mode": "observed"}},
        }
        outputs.append(
            {
                "name": "docs_out",
                "plugin": "json",
                "options": {"path": str(blobs_dir / "out" / "docs.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
                "on_write_failure": "discard",
            }
        )
    return {
        "metadata": {"name": name, "description": ""},
        "sources": sources,
        "nodes": [
            {
                "id": "lookup",
                "node_type": "transform",
                "plugin": "reference_join",
                "input": "lookup_in",
                "on_success": "main",
                "on_error": "discard",
                "options": {
                    "schema": {"mode": "observed"},
                    "tables": {"t": {"reference_format": "csv", "reference_content": _marker(reference_blob)}},
                    "lookups": [
                        {"table": "t", "key_field": "id", "reference_key_name": "id", "output": {"region": "ref['region']"}},
                    ],
                },
            }
        ],
        "outputs": outputs,
    }


def _share(client: SyncASGITestClient, session_id: UUID, *, allow_import: bool = True) -> dict[str, Any]:
    body: dict[str, object] = {"allow_import": allow_import}
    if allow_import:
        preview = client.get(f"/api/sessions/{session_id}/shareable-files")
        assert preview.status_code == 200, preview.text
        body["file_manifest_fingerprint"] = preview.json()["manifest_fingerprint"]
    marked = client.post(f"/api/sessions/{session_id}/mark-ready-for-review", json=body)
    assert marked.status_code == 200, marked.text
    return marked.json()


@dataclass
class _Shared:
    session_id: UUID
    token: str
    payload_digest: str
    blobs: dict[str, dict[str, Any]]


def _tom_shares(
    client: SyncASGITestClient,
    actor: _Actor,
    *,
    name: str = "Customer regions",
    with_rows: bool = False,
    same_file_twice: bool = False,
    allow_import: bool = True,
) -> _Shared:
    session_id = _new_session(client, actor, _TOM)
    blobs = {"a": _upload(client, session_id, "customers.csv", _CSV_A, "text/csv")}
    if same_file_twice:
        blobs["ref"] = blobs["a"]
    else:
        blobs["ref"] = _upload(client, session_id, "regions.csv", _CSV_REF, "text/csv")
    row_blobs = None
    if with_rows:
        blobs["b"] = _upload(client, session_id, "b.txt", _DOC_B, "text/plain")
        blobs["c"] = _upload(client, session_id, "c.txt", _DOC_C, "text/plain")
        row_blobs = [blobs["b"], blobs["c"]]
    _save_state(
        client,
        session_id,
        _graph(client, session_id, name=name, csv_blob=blobs["a"], reference_blob=blobs["ref"], row_blobs=row_blobs),
    )
    shared = _share(client, session_id, allow_import=allow_import)
    return _Shared(session_id=session_id, token=shared["token"], payload_digest=shared["payload_digest"], blobs=blobs)


# ── Chris's side ────────────────────────────────────────────────────────


def _import(client: SyncASGITestClient, actor: _Actor, token: str, *, as_user: str = _CHRIS, key: str | None = None) -> Any:
    actor.identity_id = as_user
    return client.post(f"/api/sessions/shared/{token}/import", headers={} if key is None else {"Idempotency-Key": key})


def _session_ids(client: SyncASGITestClient, actor: _Actor, owner: str) -> set[str]:
    """The sessions ``owner`` sees (archived sessions are not listed)."""
    actor.identity_id = owner
    listed = client.get("/api/sessions")
    assert listed.status_code == 200, listed.text
    return {session["id"] for session in listed.json()}


@pytest.fixture
def created_sessions(client: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    """Ids of every session the session service creates from here on."""
    service = client.app.state.session_service
    original = service.create_session
    created: list[UUID] = []

    async def _create_session(user_id: str, title: str, auth_provider_type: str, *, shared_import: ImportRecord | None = None) -> Any:
        record = await original(user_id, title, auth_provider_type, shared_import=shared_import)
        created.append(record.id)
        return record

    monkeypatch.setattr(service, "create_session", _create_session)
    return created


def _stored_session_ids(client: SyncASGITestClient, owner: str) -> set[str]:
    """Every session row ``owner`` has, archived ones included."""
    with client.app.state.session_engine.connect() as conn:
        return set(conn.execute(select(sessions_table.c.id).where(sessions_table.c.user_id == owner)).scalars())


def _assert_one_session_created_and_archived(
    client: SyncASGITestClient, actor: _Actor, created: list[UUID], *, listed_before: set[str]
) -> None:
    assert len(created) == 1
    with pytest.raises(SessionNotFoundError):
        asyncio.run(client.app.state.session_service.get_session(created[0]))
    assert _session_ids(client, actor, _CHRIS) == listed_before


def _assert_matches_frontend_fixture(response: Any, case: str) -> None:
    """The refusal body is byte-for-byte the one the import page's tests replay.

    ``SharedInspectView.test.tsx`` feeds each recorded body through the real
    client parser, so a change to the server's shape fails here, naming the
    fixture, instead of leaving the frontend tests green against a body the
    server no longer sends. Only per-request values are normalised: the
    request id and the plugin-snapshot fingerprint.
    """
    recorded = json.loads(_FRONTEND_REFUSAL_FIXTURE.read_text(encoding="utf-8"))[case]
    body = response.json()
    detail = body["detail"]
    if isinstance(detail, dict):
        for volatile in ("request_id", "snapshot_fingerprint"):
            if volatile in detail:
                assert isinstance(detail[volatile], str)
                assert detail[volatile]
                detail[volatile] = recorded["body"]["detail"][volatile]
    assert {"status": response.status_code, "statusText": response.reason_phrase, "body": body} == recorded


def _session_blobs(client: SyncASGITestClient, session_id: str) -> list[dict[str, Any]]:
    with client.app.state.session_engine.connect() as conn:
        rows = conn.execute(select(blobs_table).where(blobs_table.c.session_id == session_id)).mappings().all()
    return [dict(row) for row in rows]


def _current_state(client: SyncASGITestClient, session_id: str) -> Any:
    record = asyncio.run(client.app.state.session_service.get_current_state(UUID(session_id)))
    assert record is not None
    return record


def _share_path(client: SyncASGITestClient, digest: str) -> Path:
    return client.app.state.share_grants.binding.root / digest[:2] / digest


def _snapshot(client: SyncASGITestClient, shared: _Shared) -> dict[str, Any]:
    return json.loads(_share_path(client, shared.payload_digest.removeprefix("sha256:")).read_bytes())


def _issue_snapshot(client: SyncASGITestClient, shared: _Shared, saved: dict[str, Any], *, snapshot: bytes | None = None) -> str:
    signer = ShareTokenSigner(_TEST_SHARE_SIGNING_KEY)
    payload = signer.verify(shared.token)
    grant = client.app.state.share_grants.create(
        grant_id=str(uuid4()),
        scope="import",
        expires_at=payload.expires_at,
        snapshot=canonical_json(saved).encode() if snapshot is None else snapshot,
        files=tuple(_share_path(client, entry["sha256"]).read_bytes() for entry in saved["files"]),
    )
    return signer.sign(replace(payload, grant=grant, payload_digest=f"sha256:{grant.grant_hash}"))


def test_import_openapi_declares_optional_uuid_header_for_recovery() -> None:
    app = FastAPI()
    app.include_router(create_shareable_reviews_router())
    operation = app.openapi()["paths"]["/api/sessions/shared/{token}/import"]["post"]
    (header,) = (item for item in operation["parameters"] if item["name"] == "Idempotency-Key")
    assert header["in"] == "header" and header["required"] is False
    assert header["schema"] == {"type": "string", "format": "uuid"}
    assert "same" in header["description"]
    assert {"201", "409", "410", "422"} <= operation["responses"].keys()


def test_shared_import_rechecks_content_protection_routes(
    client: SyncASGITestClient,
    actor: _Actor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _tom_shares(client, actor)
    seed = client.app.state.library_state_seeder
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(client.app.state.catalog_service)

    async def seed_with_shared_route(**kwargs: Any) -> Any:
        kwargs["body"] = kwargs["body"].model_copy(update={"yaml": _runtime_yaml(on_error="main")})
        return await seed(**kwargs)

    monkeypatch.setattr(client.app.state, "plugin_snapshot_factory", StaticPluginSnapshotFactory(snapshot))
    monkeypatch.setattr(client.app.state, "library_state_seeder", seed_with_shared_route)

    response = _import(client, actor, shared.token)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_code"] == "content_protection_error_route_shares_output"


def test_keyed_receipt_replays_only_for_exact_recipient_and_preserves_fresh_posts(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    key = str(uuid4())
    original = _import(client, actor, shared.token, key=key)
    assert original.status_code == 201, original.text
    again = _import(client, actor, shared.token, key=key)
    assert again.status_code == 201 and again.json() == original.json()
    other = _import(client, actor, shared.token, as_user=_TOM, key=key)
    assert other.status_code == 201 and other.json() != original.json()
    fresh = _import(client, actor, shared.token)
    second = _import(client, actor, shared.token)
    assert fresh.status_code == second.status_code == 201
    assert len({r.json()["session_id"] for r in (original, other, fresh, second)}) == 4
    assert _import(client, actor, "different-link", key=key).status_code == 409
    assert _import(client, actor, shared.token, key="invalid").status_code == 422
    duplicate = client.post(f"/api/sessions/shared/{shared.token}/import", headers=[("Idempotency-Key", key), ("Idempotency-Key", key)])
    assert duplicate.status_code == 422
    created = UUID(original.json()["session_id"])
    asyncio.run(client.app.state.session_service.archive_session(created))
    before = _stored_session_ids(client, _CHRIS)
    assert _import(client, actor, shared.token, key=key).status_code == 410
    assert _stored_session_ids(client, _CHRIS) == before


@pytest.mark.parametrize("expired", [False, True])
def test_lost_acceptance_reply_recovers_without_source_bytes(
    expired: bool, client: SyncASGITestClient, actor: _Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    key = str(uuid4())
    original = HeldShare.accept_import
    before = _stored_session_ids(client, _CHRIS)

    def lose_reply(held: HeldShare, *, import_id: str, destination_id: str, manifest_hash: str) -> None:
        original(held, import_id=import_id, destination_id=destination_id, manifest_hash=manifest_hash)
        raise RuntimeError("lost receipt")

    with monkeypatch.context() as changed:
        changed.setattr(HeldShare, "accept_import", lose_reply)
        with pytest.raises(RuntimeError, match="lost receipt"):
            _import(client, actor, shared.token, key=key)
    assert _stored_session_ids(client, _CHRIS) == before
    with client.app.state.session_engine.connect() as conn:
        assert conn.scalar(select(shared_imports_table.c.status)) == "PREPARED"
    grant = ShareTokenSigner(_TEST_SHARE_SIGNING_KEY).verify(shared.token).grant
    if expired:
        from unittest.mock import Mock

        from elspeth.core.payload_ledger import grants
        from elspeth.web.shareable_reviews import signer

        clock = Mock(wraps=datetime)
        clock.now.return_value = grant.expires_at
        monkeypatch.setattr(grants, "read_landscape_decision_time", lambda conn: grant.expires_at)
        monkeypatch.setattr(signer, "datetime", clock)
        with pytest.raises(signer.InvalidToken, match="expired"):
            client.app.state.share_token_signer.verify(shared.token)
    else:
        client.app.state.share_grants.close(grant)
    _share_path(client, grant.grant_hash).unlink()
    for blob in shared.blobs.values():
        _share_path(client, blob["content_hash"]).unlink()
    from unittest.mock import AsyncMock

    seed = AsyncMock(wraps=client.app.state.library_state_seeder)
    monkeypatch.setattr(client.app.state, "library_state_seeder", seed)
    recovered = _import(client, actor, shared.token, key=key)
    assert recovered.status_code == 201, recovered.text
    assert {row["content_hash"] for row in _session_blobs(client, recovered.json()["session_id"])} == {
        blob["content_hash"] for blob in shared.blobs.values()
    }
    assert _import(client, actor, shared.token, key=key).json() == recovered.json()
    seed.assert_awaited_once()
    assert _stored_session_ids(client, _CHRIS) == before | {recovered.json()["session_id"]}
    assert _import(client, actor, shared.token).status_code == 401


def test_lost_publish_reply_keeps_exact_result_and_never_archives_it(
    client: SyncASGITestClient, actor: _Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    key = str(uuid4())
    seed = client.app.state.library_state_seeder
    published: list[str] = []

    async def lose_reply(**kwargs: object) -> None:
        seeded = await seed(**kwargs)
        published.append(seeded.id)
        raise RuntimeError("lost publication")

    with monkeypatch.context() as changed:
        changed.setattr(client.app.state, "library_state_seeder", lose_reply)
        with pytest.raises(RuntimeError, match="lost publication"):
            _import(client, actor, shared.token, key=key)
    (session_id,) = _session_ids(client, actor, _CHRIS)
    (state_id,) = published
    resumed = _import(client, actor, shared.token, key=key)
    assert resumed.status_code == 201
    assert resumed.json() == {"session_id": session_id, "state_id": state_id}
    assert _stored_session_ids(client, _CHRIS) == {session_id}


def test_uncertain_acceptance_is_preserved_and_never_exposed_or_replaced(
    client: SyncASGITestClient, actor: _Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    key = str(uuid4())

    def fail_before_acceptance(held: HeldShare, *, import_id: str, destination_id: str, manifest_hash: str) -> None:
        with client.app.state.session_engine.connect() as conn:
            row = conn.execute(select(shared_imports_table)).one()
            assert row.status == "PREPARED"
            assert (row.import_id, row.destination_id, row.manifest_hash) == (import_id, destination_id, manifest_hash)
            assert row.accepted_at is None and row.snapshot is not None
            assert conn.scalar(select(sessions_table.c.id).where(sessions_table.c.user_id == _CHRIS)) is None
        raise RuntimeError("acceptance not reached")

    with monkeypatch.context() as changed:
        changed.setattr(HeldShare, "accept_import", fail_before_acceptance)
        with pytest.raises(RuntimeError, match="acceptance not reached"):
            _import(client, actor, shared.token, key=key)
    assert _import(client, actor, shared.token, key=key).status_code == 409
    assert _stored_session_ids(client, _CHRIS) == set()
    with client.app.state.session_engine.connect() as conn:
        row = conn.execute(select(shared_imports_table)).one()
        assert row.status == "PREPARED" and row.snapshot is not None
    grant = client.app.state.share_token_signer.verify(shared.token).grant
    client.app.state.share_grants.close(grant)
    assert _import(client, actor, shared.token, key=key).status_code == 410
    assert _stored_session_ids(client, _CHRIS) == set()
    with client.app.state.session_engine.connect() as conn:
        row = conn.execute(select(shared_imports_table)).one()
        assert row.status == "DISCARDED" and row.snapshot is None and row.accepted_at is None
    assert _import(client, actor, shared.token).status_code == 401
    assert _import(client, actor, _tom_shares(client, actor).token).status_code == 201


def test_import_copies_files_and_rebinds_every_binding(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor, name="  Customer regions  ", with_rows=True)
    preview = client.get(f"/api/sessions/{shared.session_id}/shareable-files")
    assert preview.status_code == 200, preview.text
    assert preview.json()["importable"] is True
    assert {entry["filename"]: entry["used_by"] for entry in preview.json()["files"]} == {
        "customers.csv": ["source 'customers'"],
        "regions.csv": ["node 'lookup' (tables.t.reference_content)"],
        "b.txt": ["source 'docs'"],
        "c.txt": ["source 'docs'"],
    }
    frozen = _snapshot(client, shared)
    assert {
        entry["filename"]: [
            (binding["kind"], binding["source_name"], binding["row_index"], binding["field_path"]) for binding in entry["bindings"]
        ]
        for entry in frozen["files"]
    } == {
        "customers.csv": [("source_blob_ref", "customers", None, None)],
        "regions.csv": [("inline_content", None, None, _INLINE_PATH)],
        "b.txt": [("source_blob_rows", "docs", 0, None)],
        "c.txt": [("source_blob_rows", "docs", 1, None)],
    }

    response = _import(client, actor, shared.token)

    assert response.status_code == 201, response.text
    body = response.json()
    new_session_id = body["session_id"]
    assert new_session_id != str(shared.session_id)
    session = asyncio.run(client.app.state.session_service.get_session(UUID(new_session_id)))
    assert (session.user_id, session.title) == (_CHRIS, "Copy of Customer regions")

    copies = {row["content_hash"]: row for row in _session_blobs(client, new_session_id)}
    originals = {key: blob["content_hash"] for key, blob in shared.blobs.items()}
    assert set(copies) == set(originals.values())
    for key, content_hash in originals.items():
        assert copies[content_hash]["id"] != shared.blobs[key]["id"]
        assert copies[content_hash]["creation_modality"] == "verbatim"

    record = _current_state(client, new_session_id)
    assert str(record.id) == body["state_id"]
    customers = record.sources["customers"]["options"]
    assert customers["blob_ref"] == copies[originals["a"]]["id"]
    assert customers["path"] == copies[originals["a"]]["storage_path"]
    assert [entry["blob_id"] for entry in record.sources["docs"]["options"]["blobs"]] == [
        copies[originals["b"]]["id"],
        copies[originals["c"]]["id"],
    ]
    assert record.nodes[0]["options"]["tables"]["t"]["reference_content"] == {
        "blob_ref": copies[originals["ref"]]["id"],
        "mode": "inline_content",
        "sha256": originals["ref"],
    }
    assert deep_thaw(record.composer_meta["shared_import"]) == {
        "payload_digest": shared.payload_digest,
        "shared_by_user_id": _TOM,
        "shared_by_username": f"{_TOM}-name",
        "shared_from_session_id": str(shared.session_id),
        "shared_from_state_id": str(_current_state(client, str(shared.session_id)).id),
        "files": sorted(
            ({"sha256": content_hash, "blob_id": row["id"]} for content_hash, row in copies.items()),
            key=lambda item: item["sha256"],
        ),
    }
    serialized = json.dumps(
        {"sources": record.sources, "nodes": record.nodes, "outputs": record.outputs},
        default=str,
    )
    assert str(shared.session_id) not in serialized
    for blob in shared.blobs.values():
        assert blob["id"] not in serialized
        assert blob["storage_path"] not in serialized


def test_import_rebases_sink_paths_under_the_recipients_session(client: SyncASGITestClient, actor: _Actor) -> None:
    from elspeth.web.composer.tools._common import _validate_sink_path

    shared = _tom_shares(client, actor, with_rows=True)

    response = _import(client, actor, shared.token)

    assert response.status_code == 201, response.text
    new_session_id = response.json()["session_id"]
    data_dir = client.app.state.settings.data_dir.resolve()
    record = _current_state(client, new_session_id)
    outputs = {output["name"]: deep_thaw(output["options"]) for output in record.outputs}
    assert outputs["main"]["path"] == str(data_dir / "outputs" / new_session_id / "main.jsonl")
    assert outputs["docs_out"]["path"] == str(data_dir / "blobs" / new_session_id / "out" / "docs.jsonl")
    for options in outputs.values():
        # The re-authored path passes the composer's sink-path guard for the
        # recipient's session, unchanged.
        assert _validate_sink_path(options, str(data_dir), session_id=new_session_id) is None
    serialized = json.dumps({"sources": record.sources, "nodes": record.nodes, "outputs": record.outputs}, default=str)
    assert str(shared.session_id) not in serialized
    # Chris's copy validates as it stands: no sink path needs setting by hand.
    validated = client.post(f"/api/sessions/{new_session_id}/validate")
    assert validated.status_code == 200, validated.text
    assert validated.json()["is_valid"] is True, validated.json()["errors"]


@pytest.mark.parametrize(
    "relative_path",
    [
        "../escape.jsonl",
        "/etc/passwd",
        "",
        "nested/../../x",
        pytest.param(
            "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20 + ".jsonl",
            id="credential-shaped",
        ),
        pytest.param("a\nINFO fake log line.jsonl", id="control-character"),
        pytest.param("a" * 1025, id="longer-than-1024"),
    ],
)
def test_import_tampered_sink_path_is_an_integrity_error_and_creates_no_session(
    client: SyncASGITestClient,
    actor: _Actor,
    created_sessions: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    relative_path: str,
) -> None:
    """The snapshot is server-written; a sink path that would leave the recipient's folder is corruption."""
    shared = _tom_shares(client, actor)
    service = client.app.state.shareable_review_service
    original_hold = service.hold_snapshot

    @asynccontextmanager
    async def _hold_snapshot(*, token: str) -> AsyncIterator[Any]:
        async with original_hold(token=token) as (payload, snapshot, held):
            assert snapshot.sink_paths, "the shared graph must carry a sink path to tamper with"
            tampered = replace(snapshot.sink_paths[0], relative_path=relative_path)
            yield payload, replace(snapshot, sink_paths=(tampered, *snapshot.sink_paths[1:])), held

    monkeypatch.setattr(service, "hold_snapshot", _hold_snapshot)
    created_sessions.clear()
    stored_before = _stored_session_ids(client, _CHRIS)

    with capture_logs() as logs:
        response = _import(client, actor, shared.token)

    # The app's fail-closed AuditIntegrityError handler answers 500.
    assert response.status_code == 500, response.text
    assert response.json()["error_type"] == "audit_integrity_error"
    refusals = [log["message"] for log in logs if log["event"] == "http_audit_integrity_error"]
    assert len(refusals) == 1
    assert refusals[0].startswith("share manifest sink path for output 'main'")
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == stored_before


def test_import_one_file_bound_twice_creates_one_blob(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor, same_file_twice=True)

    response = _import(client, actor, shared.token)

    assert response.status_code == 201, response.text
    copies = _session_blobs(client, response.json()["session_id"])
    assert len(copies) == 1
    record = _current_state(client, response.json()["session_id"])
    assert record.sources["customers"]["options"]["blob_ref"] == copies[0]["id"]
    assert record.nodes[0]["options"]["tables"]["t"]["reference_content"]["blob_ref"] == copies[0]["id"]
    assert deep_thaw(record.composer_meta["shared_import"]["files"]) == [{"sha256": copies[0]["content_hash"], "blob_id": copies[0]["id"]}]


def test_import_after_sharer_deletes_file_still_succeeds(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    actor.identity_id = _TOM
    asyncio.run(client.app.state.session_service.archive_session(shared.session_id))

    response = _import(client, actor, shared.token)

    assert response.status_code == 201, response.text
    copies = {row["content_hash"] for row in _session_blobs(client, response.json()["session_id"])}
    assert copies == {shared.blobs["a"]["content_hash"], shared.blobs["ref"]["content_hash"]}


def test_import_survives_parent_file_absence(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    parent = client.app.state.settings.get_payload_store_path()
    for digest in (shared.payload_digest.removeprefix("sha256:"), *(blob["content_hash"] for blob in shared.blobs.values())):
        path = parent / digest[:2] / digest
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(_share_path(client, digest).read_bytes())
        path.unlink()

    inspected = client.get(f"/api/sessions/shared/{shared.token}")
    assert inspected.status_code == 200, inspected.text
    imported = _import(client, actor, shared.token)
    assert imported.status_code == 201, imported.text


def test_new_share_writes_only_to_share_store(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    parent = client.app.state.settings.get_payload_store_path()
    assert client.app.state.share_grants.binding.root == parent / "shares"
    digests = {shared.payload_digest.removeprefix("sha256:")}
    digests.update(blob["content_hash"] for blob in shared.blobs.values())
    for digest in digests:
        assert _share_path(client, digest).is_file()
        assert not (parent / digest[:2] / digest).exists()


def test_parent_copy_cannot_substitute_for_a_missing_dedicated_object(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    parent = client.app.state.settings.get_payload_store_path()
    digests = {shared.payload_digest.removeprefix("sha256:")}
    digests.update(blob["content_hash"] for blob in shared.blobs.values())
    for digest in digests:
        destination = parent / digest[:2] / digest
        destination.parent.mkdir(exist_ok=True)
        _share_path(client, digest).rename(destination)

    inspected = client.get(f"/api/sessions/shared/{shared.token}")
    assert inspected.status_code == 404, inspected.text
    imported = _import(client, actor, shared.token)
    assert imported.status_code == 404, imported.text
    assert _stored_session_ids(client, _CHRIS) == set()


def test_share_store_integrity_error_does_not_fall_back(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    digest = shared.payload_digest.removeprefix("sha256:")
    parent = client.app.state.settings.get_payload_store_path() / digest[:2] / digest
    parent.parent.mkdir(exist_ok=True)
    _share_path(client, digest).rename(parent)
    _share_path(client, digest).write_bytes(b"corrupt")
    with pytest.raises(IntegrityError, match="differs from the acquired digest"):
        client.get(f"/api/sessions/shared/{shared.token}")


def test_sharer_can_import_own_link(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)

    response = _import(client, actor, shared.token, as_user=_TOM)

    assert response.status_code == 201, response.text
    new_session_id = response.json()["session_id"]
    assert new_session_id != str(shared.session_id)
    session = asyncio.run(client.app.state.session_service.get_session(UUID(new_session_id)))
    assert session.user_id == _TOM


def test_import_view_only_link_is_403_and_creates_no_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]
) -> None:
    shared = _tom_shares(client, actor, allow_import=False)
    created_sessions.clear()
    stored_before = _stored_session_ids(client, _CHRIS)

    response = _import(client, actor, shared.token)

    assert response.status_code == 403, response.text
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == stored_before


def test_import_missing_frozen_file_is_404_and_creates_no_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]
) -> None:
    shared = _tom_shares(client, actor)
    _share_path(client, shared.blobs["ref"]["content_hash"]).unlink()
    created_sessions.clear()

    response = _import(client, actor, shared.token)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Shared snapshot is no longer available; ask the sender for a fresh link"
    assert created_sessions == []


def test_import_corrupt_frozen_file_raises_and_creates_no_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]
) -> None:
    shared = _tom_shares(client, actor)
    corrupt = _share_path(client, shared.blobs["ref"]["content_hash"])
    corrupt.unlink()
    corrupt.write_bytes(b"changed")
    created_sessions.clear()

    with pytest.raises(IntegrityError):
        _import(client, actor, shared.token)

    assert created_sessions == []


def test_import_oversized_yaml_is_refused_and_creates_no_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The YAML cap is checked before any session write for a valid snapshot."""
    shared = _tom_shares(client, actor)
    oversized = "#" * (MAX_RUNTIME_YAML_IMPORT_CHARS + 1)
    monkeypatch.setattr(importer_module, "generate_public_yaml", lambda _state: oversized)
    created_sessions.clear()
    stored_before = _stored_session_ids(client, _CHRIS)

    response = _import(client, actor, shared.token)

    assert response.status_code == 422, response.text
    _assert_matches_frontend_fixture(response, "yaml_too_large")
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == stored_before


@pytest.mark.parametrize("name", [17, None], ids=["numeric-name", "null-name"])
def test_import_non_text_pipeline_name_is_refused_without_creating_a_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], name: object
) -> None:
    # Current writers refuse this state. Store an example of malformed
    # pre-existing bytes under their real digest and run the ordinary loader.
    shared = _tom_shares(client, actor)
    saved = _snapshot(client, shared)
    saved["composition_snapshot"]["metadata"]["name"] = name
    saved["pipeline_metadata"]["name"] = name
    token = _issue_snapshot(client, shared, saved)
    before = _stored_session_ids(client, _CHRIS)
    created_sessions.clear()

    response = _import(client, actor, token)
    resolved = client.get(f"/api/sessions/shared/{token}")

    _assert_matches_frontend_fixture(response, "non_text_pipeline_name")
    assert resolved.status_code == 422, resolved.text
    assert resolved.json()["detail"]["error_type"] == "shared_pipeline_name_not_text"
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == before


def test_shared_import_keeps_one_emoji_in_the_opened_draft(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor)
    saved = _snapshot(client, shared)
    saved["composition_snapshot"]["outputs"][0]["options"]["note"] = "😀"
    snapshot = json.dumps(saved, ensure_ascii=True).encode()
    assert rb"\ud83d\ude00" in snapshot
    imported = _import(client, actor, _issue_snapshot(client, shared, saved, snapshot=snapshot))
    assert imported.status_code == 201, imported.text
    opened = client.get(f"/api/sessions/{imported.json()['session_id']}/state")
    assert opened.status_code == 200, opened.text
    assert opened.json()["id"] == imported.json()["state_id"]
    assert opened.json()["outputs"][0]["options"]["note"] == "😀"


def test_long_prompt_can_be_read_but_import_names_the_sharers_file_remedy(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]
) -> None:
    from elspeth.web.composer.yaml_generator import generate_public_composition_dict
    from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state

    shared = _tom_shares(client, actor)
    saved = _snapshot(client, shared)
    state = _amended_approved_state(amendments={"category": "many words " * 60, "audience": "new users"})
    (review_node,) = generate_public_composition_dict(state)["nodes"]
    nodes = saved["composition_snapshot"]["nodes"]
    nodes[0]["on_success"] = review_node["input"]
    nodes.append(review_node)
    token = _issue_snapshot(client, shared, saved)
    created_sessions.clear()
    response = _import(client, actor, token)
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert all(word in detail for word in ("code_themes", "prompt_template", "person who shared it", "UTF-8 text file", "bind"))
    assert "inline_blob_bindings" not in detail and created_sessions == []
    assert client.get(f"/api/sessions/shared/{token}").status_code == 200


def test_a_shared_pipeline_that_could_not_be_opened_is_refused_and_creates_nothing(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]
) -> None:
    shared = _tom_shares(client, actor)
    saved = _snapshot(client, shared)
    sources = saved["composition_snapshot"]["sources"]
    name = next(iter(sources))
    sources[name.upper()] = sources.pop(name)
    token = _issue_snapshot(client, shared, saved)
    before = _stored_session_ids(client, _CHRIS)
    created_sessions.clear()

    response = _import(client, actor, token)

    assert response.status_code == 400, response.text
    assert f"Source name '{name.upper()}' must be lowercase. Suggested fix: '{name}'." in response.json()["detail"]
    assert response.json()["detail"].endswith("Ask the person who shared it to correct the pipeline and share it again.")
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == before


@pytest.mark.parametrize("damage", ["missing-field", "non-text-plugin", "undeclared-field"])
def test_unreadable_shared_composition_is_a_final_refusal_on_resolve_and_import(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], damage: str
) -> None:
    """A stored snapshot the reader refuses is one stable 422 on both the view and the import, and creates nothing."""
    shared = _tom_shares(client, actor)
    saved = _snapshot(client, shared)
    composition = saved["composition_snapshot"]
    source = next(iter(composition["sources"].values()))
    if damage == "missing-field":
        del composition["metadata"]["description"]
    elif damage == "non-text-plugin":
        source["plugin"] = ["STORED_PLUGIN_CANARY"]
    else:
        source["undeclared"] = True
    token = _issue_snapshot(client, shared, saved)
    before = _stored_session_ids(client, _CHRIS)
    created_sessions.clear()

    actor.identity_id = _CHRIS
    resolved = client.get(f"/api/sessions/shared/{token}")
    imported = _import(client, actor, token)

    _assert_matches_frontend_fixture(imported, "unreadable_composition")
    assert resolved.status_code == 422, resolved.text
    assert resolved.json()["detail"]["error_type"] == imported.json()["detail"]["error_type"]
    assert resolved.json()["detail"]["detail"] == imported.json()["detail"]["detail"]
    for response in (resolved, imported):
        assert "STORED_PLUGIN_CANARY" not in response.text
    assert created_sessions == []
    assert _stored_session_ids(client, _CHRIS) == before


def test_import_invalid_token_is_401(client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID]) -> None:
    response = _import(client, actor, "not-a-real-token")

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Invalid or expired share token"
    assert created_sessions == []


def test_import_without_seeder_is_503_and_creates_no_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    monkeypatch.delattr(client.app.state, "library_state_seeder")
    created_sessions.clear()

    response = _import(client, actor, shared.token)

    assert response.status_code == 503, response.text
    assert created_sessions == []


def test_import_over_quota_archives_the_new_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    listed_before = _session_ids(client, actor, _CHRIS)
    monkeypatch.setattr(client.app.state.blob_service, "_max_storage_per_session", 1)
    created_sessions.clear()

    response = _import(client, actor, shared.token)

    assert response.status_code == 413, response.text
    detail = response.json()["detail"]
    assert UUID(detail.pop("request_id"))
    assert detail == {
        "error_type": "storage_quota_exceeded",
        "dimension": "storage",
        "scope": "session",
        "limit": "1",
        "cap": None,
        "ceiling": None,
        "usage": "0",
    }
    assert str(created_sessions[0]) not in response.text
    _assert_one_session_created_and_archived(client, actor, created_sessions, listed_before=listed_before)
    with client.app.state.session_engine.connect() as conn:
        archived = conn.execute(select(shared_imports_table)).one()
        assert archived.status == "DISCARDED" and archived.accepted_at is not None
        assert archived.snapshot is None and conn.scalar(select(shared_import_files_table.c.content)) is None


def test_keyed_quota_refusal_keeps_copy_for_recovery_after_closure(
    client: SyncASGITestClient, actor: _Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor)
    key = str(uuid4())
    with monkeypatch.context() as changed:
        changed.setattr(client.app.state.blob_service, "_max_storage_per_session", 1)
        assert _import(client, actor, shared.token, key=key).status_code == 413
    with client.app.state.session_engine.connect() as conn:
        accepted = conn.execute(select(shared_imports_table)).one()
        assert accepted.status == "ACCEPTED" and accepted.keyed
        assert accepted.snapshot is not None
    grant = ShareTokenSigner(_TEST_SHARE_SIGNING_KEY).verify(shared.token).grant
    client.app.state.share_grants.close(grant)
    resumed = _import(client, actor, shared.token, key=key)
    assert resumed.status_code == 201, resumed.text
    assert _session_ids(client, actor, _CHRIS) == {resumed.json()["session_id"]}
    with client.app.state.session_engine.connect() as conn:
        published = conn.execute(select(shared_imports_table)).one()
        assert published.import_id == accepted.import_id and published.accepted_at == accepted.accepted_at
        assert published.status == "PUBLISHED" and published.snapshot is None


def test_import_copy_hash_mismatch_archives_the_new_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R12: a copy whose content hash differs from the manifest is an integrity anomaly."""
    shared = _tom_shares(client, actor)
    blob_service = client.app.state.blob_service
    original_create = blob_service.create_blob
    tampered = shared.blobs["ref"]["content_hash"]

    async def _wrong_copy(*args: Any, **kwargs: Any) -> Any:
        created = await original_create(*args, **kwargs)
        return replace(created, content_hash="a" * 64) if created.content_hash == tampered else created

    monkeypatch.setattr(blob_service, "create_blob", _wrong_copy)
    listed_before = _session_ids(client, actor, _CHRIS)
    created_sessions.clear()

    response = _import(client, actor, shared.token)

    # The app's AuditIntegrityError handler answers 500.
    assert response.status_code == 500, response.text
    _assert_one_session_created_and_archived(client, actor, created_sessions, listed_before=listed_before)


class _FactoryWithout:
    """The app's plugin snapshot factory with one plugin made unavailable.

    Keeps both entry points of ``RequestPluginSnapshotFactory``: routes call
    it with a user, and the app's composer worker calls ``for_user_id`` on
    every scan. A bare function would serve the routes but kill the worker.
    """

    def __init__(self, wrapped: RequestPluginSnapshotFactory, removed: PluginId) -> None:
        self._wrapped = wrapped
        self._removed = removed

    def __call__(self, user: UserIdentity) -> PluginAvailabilitySnapshot:
        return self.for_user_id(user.user_id)

    def for_user_id(self, user_id: str) -> PluginAvailabilitySnapshot:
        snapshot = self._wrapped.for_user_id(user_id)
        return replace(snapshot, available=snapshot.available - {self._removed})


def test_import_seed_failure_archives_the_new_session(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _tom_shares(client, actor, with_rows=True)
    listed_before = _session_ids(client, actor, _CHRIS)
    created_sessions.clear()
    blob_rows = PluginId("source", "blob_rows")
    monkeypatch.setattr(
        client.app.state,
        "plugin_snapshot_factory",
        _FactoryWithout(client.app.state.plugin_snapshot_factory, blob_rows),
    )
    # The app's composer worker resolves the factory by principal id on every
    # scan; a stand-in it cannot use kills the worker and drains the app.
    assert blob_rows not in composer_app_services(client.app).plugin_snapshot_for_user_id(_CHRIS).available

    response = _import(client, actor, shared.token)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["plugin_id"] == str(blob_rows)
    _assert_matches_frontend_fixture(response, "plugin_policy")
    _assert_one_session_created_and_archived(client, actor, created_sessions, listed_before=listed_before)


def test_import_archive_cancellation_escapes_unchanged(client: SyncASGITestClient, actor: _Actor, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancellation raised while archiving a failed import escapes as itself.

    The import failure does not replace it, and it is not counted as an
    archive failure.
    """
    shared = _tom_shares(client, actor)
    actor.identity_id = _CHRIS
    import_error = RuntimeError("seed failed after session creation")
    cancellation = asyncio.CancelledError("archive cancelled")
    archived: list[UUID] = []
    telemetry = build_sessions_telemetry()
    counter = telemetry.import_archive_failed_total

    async def failing_seed(**_kwargs: object) -> None:
        raise import_error

    async def cancelled_archive(session_id: UUID) -> None:
        archived.append(session_id)
        raise cancellation

    monkeypatch.setattr(client.app.state, "library_state_seeder", failing_seed)
    monkeypatch.setattr(client.app.state, "sessions_telemetry", telemetry)
    monkeypatch.setattr(client.app.state.session_service, "archive_session", cancelled_archive)

    async def post_import(http_client: Any) -> BaseException:
        try:
            await http_client.post(f"/api/sessions/shared/{shared.token}/import")
        except BaseException as error:
            return error
        raise AssertionError("import completed normally")

    error = client.run_in_one_loop(post_import)

    assert error is cancellation
    assert error.__cause__ is None
    assert len(archived) == 1
    assert counter.calls == []


def _abandoned_draft(client: SyncASGITestClient, actor: _Actor, token: str, created: list[UUID], monkeypatch: pytest.MonkeyPatch) -> UUID:
    """A draft whose import failed and whose deletion never ran."""
    created.clear()

    async def failing_seed(**_kwargs: object) -> None:
        raise RuntimeError("seed failed after session creation")

    async def never_deleted(session_id: UUID) -> None:
        assert session_id == created[0]

    with monkeypatch.context() as stopped:
        stopped.setattr(client.app.state, "library_state_seeder", failing_seed)
        stopped.setattr(client.app.state.session_service, "archive_session", never_deleted)
        with pytest.raises(RuntimeError, match="seed failed after session creation"):
            _import(client, actor, token)
    (draft,) = created
    return draft


def _interrupt_deletion(client: SyncASGITestClient, draft: UUID, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Leave what a server killed while it records the deletion of ``draft`` leaves on disk."""

    class Killed(BaseException):
        pass

    def killed(*_args: object) -> None:
        raise Killed

    data_dir = client.app.state.settings.data_dir
    identity = ArchiveQuarantineIdentity(session_id=draft, operation_id=uuid4(), operation_epoch=1)
    with monkeypatch.context() as stopped:
        stopped.setattr(archive_quarantine, "_publish_manifest", killed)
        with pytest.raises(Killed):
            archive_quarantine.prepare_archive_quarantine(data_dir, identity, source_present=True)
    leftover = archive_quarantine.archive_quarantine_paths(data_dir, identity).manifest_temp
    assert leftover.is_file()
    return leftover


@pytest.mark.parametrize("keyed_retry", [False, True])
def test_one_undeletable_draft_does_not_stop_another_users_import(
    client: SyncASGITestClient, actor: _Actor, created_sessions: list[UUID], monkeypatch: pytest.MonkeyPatch, keyed_retry: bool
) -> None:
    """A draft whose deletion cannot finish costs only itself; the sweep goes on to the next draft."""
    shared = _tom_shares(client, actor)
    key = str(uuid4()) if keyed_retry else None
    if keyed_retry:
        with monkeypatch.context() as changed:
            changed.setattr(client.app.state.blob_service, "_max_storage_per_session", 1)
            assert _import(client, actor, shared.token, as_user=_TOM, key=key).status_code == 413
    damaged = _abandoned_draft(client, actor, shared.token, created_sessions, monkeypatch)
    sound = _abandoned_draft(client, actor, shared.token, created_sessions, monkeypatch)
    assert _stored_session_ids(client, _CHRIS) == {str(damaged), str(sound)}
    # Both are now older than the sweep's idle interval; the damaged one comes first.
    with client.app.state.session_engine.begin() as conn:
        for day, draft in enumerate((damaged, sound), start=1):
            aged = conn.execute(
                shared_import_attempts_table.update()
                .where(shared_import_attempts_table.c.session_id == str(draft))
                .values(created_at=datetime(2026, 1, day, tzinfo=UTC))
            )
            assert aged.rowcount == 1
    leftover = _interrupt_deletion(client, damaged, monkeypatch)

    with capture_logs() as logs:
        response = _import(client, actor, shared.token, as_user=_TOM, key=key)

    assert response.status_code == 201, response.text
    assert response.json()["session_id"] in _session_ids(client, actor, _TOM)
    # The damaged draft is kept, stays hidden from its user and is reported. The sound one is gone.
    assert _stored_session_ids(client, _CHRIS) == {str(damaged)}
    assert leftover.is_file()
    assert _session_ids(client, actor, _CHRIS) == set()
    reported = [entry for entry in logs if entry["event"] == "shared_import_draft_cleanup_failed"]
    assert [(entry["session_id"], entry["error_type"], entry["log_level"]) for entry in reported] == [
        (str(damaged), "ArchiveQuarantineIntegrityError", "error")
    ]
    assert str(client.app.state.settings.data_dir) not in str(reported)
    # Its own deletion still refuses.
    with pytest.raises(ArchiveQuarantineIntegrityError, match="invalid entry set"):
        asyncio.run(client.app.state.session_service.archive_session(damaged))


def test_import_blank_pipeline_name_uses_fallback_title(client: SyncASGITestClient, actor: _Actor) -> None:
    shared = _tom_shares(client, actor, name="  ")

    response = _import(client, actor, shared.token)

    assert response.status_code == 201, response.text
    session = asyncio.run(client.app.state.session_service.get_session(UUID(response.json()["session_id"])))
    assert session.title == "Copy of shared pipeline"


@pytest.mark.parametrize("outcome", ["created", "create_failed", "archive_failed"])
def test_cancelled_import_creation_joins_and_archives(client: SyncASGITestClient, actor: _Actor, outcome: str) -> None:
    shared = _tom_shares(client, actor)
    actor.identity_id = _CHRIS
    session_id = uuid4()
    create_started = asyncio.Event()
    finish_create = asyncio.Event()
    create_failed = asyncio.Event()
    archived: list[UUID] = []
    archive_error = AuditIntegrityError("archive failed")

    class BlockedSessionService:
        async def create_session(self, user_id: str, title: str, auth_provider_type: str, *, shared_import: ImportRecord) -> Any:
            assert shared_import.receipt is not None
            create_started.set()
            await finish_create.wait()
            if outcome == "create_failed":
                create_failed.set()
                raise RuntimeError("create failed")
            return SimpleNamespace(id=session_id)

        async def archive_session(self, created_id: UUID) -> None:
            archived.append(created_id)
            if outcome == "archive_failed":
                raise archive_error

    client.app.state.session_service = BlockedSessionService()

    async def cancel_mid_create(http_client: Any) -> Any:
        async with _assert_no_loop_exception_events():
            request_task = asyncio.create_task(http_client.post(f"/api/sessions/shared/{shared.token}/import"))
            await create_started.wait()
            request_task.cancel("import cancelled")
            finish_create.set()
            if outcome == "archive_failed":
                return await request_task
            try:
                await request_task
            except BaseException as error:
                return error
            raise AssertionError("cancelled request completed normally")

    error = client.run_in_one_loop(cancel_mid_create)
    if outcome == "archive_failed":
        assert error.status_code == 500
    else:
        assert isinstance(error, asyncio.CancelledError)
        assert error.args == ("import cancelled",)
    assert create_failed.is_set() is (outcome == "create_failed")
    assert archived == ([] if outcome == "create_failed" else [session_id])


def _create_session_with_cancellation_cleanup() -> Any:
    """Resolve the helper at call time, so this file still collects on a tree without it."""
    assert importlib.util.find_spec("elspeth.web.sessions.creation") is not None, (
        "elspeth.web.sessions.creation is missing: nothing archives a session created after its import was cancelled"
    )
    return importlib.import_module("elspeth.web.sessions.creation").create_session_with_cancellation_cleanup


@pytest.mark.asyncio
async def test_cancelled_session_creation_preserves_archive_integrity_failure() -> None:
    session_id = uuid4()
    create_started = asyncio.Event()
    finish_create = asyncio.Event()
    archive_error = AuditIntegrityError("archive failed")

    class BlockedSessionService:
        async def create_session(self, user_id: str, title: str, auth_provider_type: str) -> Any:
            create_started.set()
            await finish_create.wait()
            return SimpleNamespace(id=session_id)

        async def archive_session(self, created_id: UUID) -> None:
            assert created_id == session_id
            raise archive_error

    async with _assert_no_loop_exception_events():
        task = asyncio.create_task(_create_session_with_cancellation_cleanup()(BlockedSessionService(), _CHRIS, "Copy", "local"))
        await create_started.wait()
        task.cancel("import cancelled")
        finish_create.set()
        with pytest.raises(AuditIntegrityError) as raised:
            await task
        assert raised.value is archive_error
        assert isinstance(raised.value.__cause__, asyncio.CancelledError)
        assert raised.value.__cause__.args == ("import cancelled",)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_cause", [False, True])
async def test_cancelled_session_creation_surfaces_archive_failure_with_cause(existing_cause: bool) -> None:
    session_id = uuid4()
    create_started = asyncio.Event()
    finish_create = asyncio.Event()
    driver_error = OSError("driver failed")
    archive_error = ArchiveQuarantineIntegrityError("quarantine failed")

    class BlockedSessionService:
        async def create_session(self, user_id: str, title: str, auth_provider_type: str) -> Any:
            create_started.set()
            await finish_create.wait()
            return SimpleNamespace(id=session_id)

        async def archive_session(self, created_id: UUID) -> None:
            assert created_id == session_id
            if existing_cause:
                raise archive_error from driver_error
            raise archive_error

    async with _assert_no_loop_exception_events():
        task = asyncio.create_task(_create_session_with_cancellation_cleanup()(BlockedSessionService(), _CHRIS, "Copy", "local"))
        await create_started.wait()
        task.cancel("import cancelled")
        finish_create.set()
        with pytest.raises(ArchiveQuarantineIntegrityError) as raised:
            await task
        assert raised.value is archive_error
        if existing_cause:
            assert raised.value.__cause__ is driver_error
            assert isinstance(raised.value.__context__, asyncio.CancelledError)
            assert raised.value.__context__.args == ("import cancelled",)
        else:
            assert isinstance(raised.value.__cause__, asyncio.CancelledError)
            assert raised.value.__cause__.args == ("import cancelled",)


@pytest.mark.asyncio
async def test_second_cancellation_waits_for_session_archive() -> None:
    session_id = uuid4()
    create_started = asyncio.Event()
    finish_create = asyncio.Event()
    archive_started = asyncio.Event()
    finish_archive = asyncio.Event()
    archive_completed = asyncio.Event()
    archived: list[UUID] = []

    class BlockedSessionService:
        async def create_session(self, user_id: str, title: str, auth_provider_type: str) -> Any:
            create_started.set()
            await finish_create.wait()
            return SimpleNamespace(id=session_id)

        async def archive_session(self, created_id: UUID) -> None:
            archive_started.set()
            await finish_archive.wait()
            archived.append(created_id)
            archive_completed.set()

    async with _assert_no_loop_exception_events():
        task = asyncio.create_task(_create_session_with_cancellation_cleanup()(BlockedSessionService(), _CHRIS, "Copy", "local"))
        await create_started.wait()
        task.cancel("first cancellation")
        finish_create.set()
        await archive_started.wait()
        task.cancel("second cancellation")
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done()
        assert not archive_completed.is_set()
        finish_archive.set()
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        assert raised.value.args == ("first cancellation",)
        assert archive_completed.is_set()
        assert archived == [session_id]


def _reversed_names_from_uploads(client: SyncASGITestClient, session_id: UUID, inputs: Path) -> dict[str, Any]:
    """The pipeline of ``reversed_names`` with uploaded source files, and steps that need no plugin option."""
    graph = reversed_names(inputs, client.app.state.settings.data_dir / "outputs" / str(session_id)).to_dict()
    for name, source in graph["sources"].items():
        blob = _upload(client, session_id, f"{name}.csv", (inputs / f"{name}.csv").read_bytes(), "text/csv")
        source["options"] = {"path": blob["storage_path"], "blob_ref": blob["id"], "schema": {"mode": "observed"}}
    for node in graph["nodes"]:
        if node["plugin"] is not None:
            node |= {"plugin": "passthrough", "options": {"schema": {"mode": "observed"}}}
    return graph


def test_a_shared_pipeline_keeps_its_declared_order_for_the_viewer_and_in_the_copy(
    client: SyncASGITestClient, actor: _Actor, tmp_path: Path
) -> None:
    """The last branch of a union merge wins and sources are read in turn, so a sorted copy would compute other values."""
    session_id = _new_session(client, actor, _TOM)
    declared = _reversed_names_from_uploads(client, session_id, tmp_path)
    _save_state(client, session_id, declared)
    actor.identity_id = _TOM
    shown_to_owner = yaml.safe_load(client.get(f"/api/sessions/{session_id}/state/yaml").json()["yaml"])
    assert list(shown_to_owner["sources"]) == ["zeta", "alpha"]
    assert list(shown_to_owner["coalesce"][0]["branches"]) == ["b", "a"]

    token = _share(client, session_id)["token"]
    actor.identity_id = _CHRIS
    seen = client.get(f"/api/sessions/shared/{token}")
    assert seen.status_code == 200, seen.text
    imported = _import(client, actor, token)
    assert imported.status_code == 201, imported.text
    copied = _current_state(client, imported.json()["session_id"])

    # The import names the recipient's own copy of each file, so these two options are new.
    for source in declared["sources"].values():
        del source["options"]["path"], source["options"]["blob_ref"]
    assert OTHER_SCRIPTS in seen.json()["pipeline_metadata"]["description"]
    assert lost_orders(shown_to_owner, yaml.safe_load(seen.json()["yaml"])) == []
    assert lost_orders(declared["sources"], seen.json()["composition_snapshot"]["sources"]) == []
    assert lost_orders(declared["sources"], deep_thaw(copied.sources)) == []
    # The import regroups the list of nodes by kind, so each node is compared with the one of the same id.
    declared_nodes = {node["id"]: node for node in declared["nodes"]}
    for nodes in (seen.json()["composition_snapshot"]["nodes"], deep_thaw(copied.nodes)):
        by_id = {node["id"]: node for node in nodes}
        assert by_id.keys() == declared_nodes.keys()
        assert lost_orders(declared_nodes, {node_id: by_id[node_id] for node_id in declared_nodes}) == []
        assert list(by_id["merge"]["branches"]) == ["b", "a"]
        assert list(by_id["union"]["branches"]) == ["d", "c"]


def test_a_graph_with_text_that_utf_8_cannot_write_gets_no_share_link(client: SyncASGITestClient, actor: _Actor, tmp_path: Path) -> None:
    """The composer and the YAML import refuse such text, so only a graph that was changed in the store can hold it."""
    session_id = _new_session(client, actor, _TOM)
    graph = _reversed_names_from_uploads(client, session_id, tmp_path)
    graph["metadata"]["description"] = "half \ud800 pair"
    _save_state(client, session_id, graph)
    actor.identity_id = _TOM

    assert client.get(f"/api/sessions/{session_id}/state").status_code == 409  # the graph does not open
    with pytest.raises(ValueError, match="half of a surrogate pair"):
        client.post(f"/api/sessions/{session_id}/mark-ready-for-review", json={"allow_import": False})
