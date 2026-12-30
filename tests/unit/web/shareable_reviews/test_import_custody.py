"""Independent Sessions ownership before and after a share import is accepted."""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from typing import Literal
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Connection, Engine, inspect, select
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import ImportAcceptance, ShareGrant
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.payload_ledger import grants as grant_module
from elspeth.core.payload_ledger.grants import ImportPending, ShareGrants
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions import shared_imports
from elspeth.web.sessions.creation import create_session_with_cancellation_cleanup
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    SESSION_SCHEMA_EPOCH,
    blobs_table,
    composition_states_table,
    sessions_table,
    shared_import_attempts_table,
    shared_import_files_table,
    shared_imports_table,
)
from elspeth.web.sessions.protocol import CompositionStateData, SessionNotFoundError
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.shared_imports import (
    CopyManifest,
    ImportConflict,
    ImportRequest,
    PreparedImport,
    SessionImportRepository,
)
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import fenced_operation_context

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_BYTES = b"location\nPerth\n"


def _copy(sessions: Engine) -> PreparedImport:
    with sessions.begin() as conn:
        ensure_test_identity(conn, identity_id="recipient")
    snapshot = json.dumps(
        {
            "pipeline_metadata": {},
            "composition_snapshot": {},
            "yaml": "pipeline",
            "audit_readiness": {},
            "created_by_user_id": "author",
            "created_by_username": "owner",
            "compartment_id": None,
            "import_allowed": True,
            "sink_paths": [],
            "files": [
                {
                    "sha256": sha256(_BYTES).hexdigest(),
                    "size_bytes": len(_BYTES),
                    "filename": "locations.csv",
                    "mime_type": "text/csv",
                    "bindings": [
                        {"kind": "source_blob_ref", "source_name": "input", "row_index": None, "field_path": None, "encoding": None}
                    ],
                }
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    grant = ShareGrant("shares", "share", "import", sha256(snapshot).hexdigest(), _NOW)
    request = ImportRequest("recipient", "local", uuid4(), sha256(b"link").hexdigest(), keyed=True)
    manifest = CopyManifest(request, uuid4().hex, uuid4(), grant, uuid4(), uuid4(), 1, len(snapshot) + len(_BYTES))
    return PreparedImport(manifest, snapshot, (_BYTES,))


def _receipt(manifest: CopyManifest) -> ImportAcceptance:
    return ImportAcceptance(
        manifest.import_id, manifest.grant.grant_id, str(manifest.destination_id), manifest.manifest_hash, _NOW - timedelta(seconds=1)
    )


def _session(conn: Connection, user_id: str = "recipient") -> UUID:
    session_id = uuid4()
    conn.execute(
        sessions_table.insert().values(
            id=str(session_id), user_id=user_id, auth_provider_type="local", title="Copy", created_at=_NOW, updated_at=_NOW
        )
    )
    return session_id


def _copy_state(conn: Connection, manifest: CopyManifest, session_id: UUID, *, wrong_digest: bool) -> CompositionStateData:
    blob_id = str(uuid4())
    digest = sha256(_BYTES).hexdigest()
    conn.execute(
        blobs_table.insert().values(
            id=blob_id,
            session_id=str(session_id),
            filename="locations.csv",
            mime_type="text/csv",
            size_bytes=len(_BYTES),
            content_hash=digest,
            storage_path="locations.csv",
            created_at=_NOW,
            created_by="user",
        )
    )
    meta = {
        "payload_digest": "sha256:" + manifest.grant.grant_hash,
        "shared_by_user_id": "author",
        "shared_by_username": "owner",
        "shared_from_session_id": str(manifest.source_session_id),
        "shared_from_state_id": str(manifest.source_state_id),
        "files": [{"sha256": "a" * 64 if wrong_digest else digest, "blob_id": blob_id}],
    }
    return CompositionStateData(composer_meta={"shared_import": meta})


def _seed(
    sessions: Engine,
    manifest: CopyManifest | None,
    session_id: UUID,
    *,
    wrong_digest: bool = False,
    omit: Literal["column", "record"] | None = None,
) -> UUID:
    """Keep the copy, checkpoint and publication atomic. A plain seed leaves the draft unpublished."""
    service = SessionServiceImpl(sessions, telemetry=build_sessions_telemetry(), log=structlog.get_logger())
    sid = str(session_id)
    with (
        fenced_operation_context(sessions, session_id) as context,
        service._session_process_locked_begin(sid) as conn,
        service._session_write_lock(conn, sid),
    ):
        state = CompositionStateData() if manifest is None else _copy_state(conn, manifest, session_id, wrong_digest=wrong_digest)
        if omit is not None:
            state = replace(state, composer_meta=None if omit == "column" else {})
        state_id = service._insert_composition_checkpoint(
            conn,
            session_id=sid,
            state=state,
            created_at=_NOW,
            provenance="session_seed",
            session_operation_context=context,
        )
        if manifest is not None:
            shared_imports.publish_import_on(conn, session_id=sid, seed_id=state_id, result_id=state_id)
    return UUID(state_id)


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[Engine]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        yield engine
    finally:
        engine.dispose()


def test_import_repository_requires_a_supported_dialect(sessions: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions.dialect, "name", "unsupported")
    with pytest.raises(NotImplementedError, match="unsupported session database dialect"):
        SessionImportRepository(sessions, private_file_limit=2048)


class ImportCustodyCases:
    @pytest.mark.parametrize("mismatch", ["recipient", "already_seeded"])
    def test_withdrawing_a_draft_requires_exact_unpublished_destination(self, sessions: Engine, mismatch: str) -> None:
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        copy = _copy(sessions)
        repo.prepare(copy)
        accepted = repo.accept(copy.manifest, _receipt(copy.manifest))
        with sessions.begin() as conn:
            draft = _session(conn)
            shared_imports.attach_import_on(conn, accepted, session_id=draft)
            conn.execute(shared_import_attempts_table.update().values(created_at=_NOW))
            if mismatch == "recipient":
                ensure_test_identity(conn, identity_id="another")
                conn.execute(sessions_table.update().where(sessions_table.c.id == str(draft)).values(user_id="another"))
        if mismatch == "already_seeded":
            _seed(sessions, None, draft)
        other = _copy(sessions)
        repo.prepare(other)
        other_accepted = repo.accept(other.manifest, _receipt(other.manifest))
        with sessions.begin() as conn:
            sound = _session(conn)
            shared_imports.attach_import_on(conn, other_accepted, session_id=sound)
            conn.execute(
                shared_import_attempts_table.update()
                .where(shared_import_attempts_table.c.session_id == str(sound))
                .values(created_at=_NOW + timedelta(seconds=1))
            )
        # The sweep never hands the mismatched draft to deletion, reports it, and goes on.
        with capture_logs() as logs:
            assert repo.orphans(limit=2, idle_seconds=60) == (sound,)
        assert [(entry["event"], entry["session_id"], entry["import_id"], entry["log_level"]) for entry in logs] == [
            ("shared_import_draft_unfit", str(draft), copy.manifest.import_id, "error")
        ]
        # Its own withdrawal still fails closed.
        with pytest.raises(AuditIntegrityError):
            repo.abandon(accepted, draft)
        with sessions.connect() as conn:
            withdrawn = dict(
                conn.execute(select(shared_import_attempts_table.c.session_id, shared_import_attempts_table.c.abandoned_at)).tuples().all()
            )
        assert withdrawn[str(draft)] is None and withdrawn[str(sound)] is not None
        assert repo.lookup(copy.manifest.request) == accepted

    def test_two_concurrent_consumers_publish_one_exact_session(self, sessions: Engine) -> None:
        copy = _copy(sessions)
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        repo.prepare(copy)
        accepted = repo.accept(copy.manifest, _receipt(copy.manifest))
        with sessions.begin() as conn:
            attempts = (_session(conn), _session(conn))
            for draft in attempts:
                shared_imports.attach_import_on(conn, accepted, session_id=draft)
        barrier = Barrier(2)

        def publish(draft: UUID) -> UUID | None:
            barrier.wait()
            try:
                return _seed(sessions, copy.manifest, draft)
            except ImportConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(publish, attempts))
        assert results.count(None) == 1
        winner = repo.lookup(copy.manifest.request)
        assert winner is not None and winner.session_id in attempts
        assert winner.state_id == results[attempts.index(winner.session_id)]
        assert not repo.abandon(accepted, winner.session_id)
        loser = attempts[results.index(None)]
        assert repo.abandon(accepted, loser)
        with sessions.connect() as conn:
            assert conn.scalars(select(composition_states_table.c.session_id)).all() == [str(winner.session_id)]
            assert conn.scalars(select(blobs_table.c.session_id)).all() == [str(winner.session_id)]
            assert conn.scalar(select(shared_import_files_table.c.content)) is None

    def test_recipient_count_also_bounds_empty_imports_and_abandoned_drafts(self, sessions: Engine) -> None:
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        base = _copy(sessions)
        source = json.loads(base.snapshot)
        source["files"] = []
        snapshot = json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
        grant = replace(base.manifest.grant, grant_hash=sha256(snapshot).hexdigest())

        def another() -> PreparedImport:
            next_request = replace(base.manifest.request, request_id=uuid4())
            manifest = replace(
                base.manifest,
                grant=grant,
                request=next_request,
                destination_id=uuid4(),
                import_id=uuid4().hex,
                file_count=0,
                size_bytes=len(snapshot),
            )
            return PreparedImport(manifest, snapshot, ())

        first = another()
        repo.prepare(first)
        accepted = repo.accept(first.manifest, _receipt(first.manifest))
        for _ in range(9):
            repo.prepare(another())
        with pytest.raises(shared_imports.ImportCapacityExceeded):
            repo.prepare(another())
        with sessions.begin() as conn:
            for _ in range(10):
                shared_imports.attach_import_on(conn, accepted, session_id=_session(conn))
        with pytest.raises(shared_imports.ImportCapacityExceeded), sessions.begin() as conn:
            shared_imports.attach_import_on(conn, accepted, session_id=_session(conn))

    def test_pending_budget_serializes_the_last_slot_per_identity(self, sessions: Engine) -> None:
        first, second = _copy(sessions), _copy(sessions)
        repo = SessionImportRepository(sessions, private_file_limit=len(_BYTES))
        barrier = Barrier(2)

        def attempt(copy: PreparedImport) -> bool:
            barrier.wait()
            try:
                repo.prepare(copy)
            except shared_imports.ImportCapacityExceeded:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(attempt, (first, second)))
        assert sorted(results) == [False, True]
        winner, other = (first, second) if results[0] else (second, first)
        accepted = repo.accept(winner.manifest, _receipt(winner.manifest))
        with pytest.raises(shared_imports.ImportCapacityExceeded):
            repo.prepare(other)
        with sessions.begin() as conn:
            ensure_test_identity(conn, identity_id="another")
        different = replace(other.manifest.request, user_id="another")
        clone = replace(other.manifest, import_id=uuid4().hex, destination_id=uuid4(), request=different)
        repo.prepare(replace(other, manifest=clone))
        with sessions.begin() as conn:
            session_id = _session(conn)
            shared_imports.attach_import_on(conn, accepted, session_id=session_id)
        _seed(sessions, winner.manifest, session_id)
        repo.prepare(other)
        assert repo.read_copy(other.manifest) == other

    def test_bounded_cleanup_never_discards_keyed_or_attached_acceptance(self, sessions: Engine) -> None:
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        stored = []
        for keyed in (True, False, False, False):
            copy = _copy(sessions)
            manifest = replace(copy.manifest, request=replace(copy.manifest.request, keyed=keyed))
            repo.prepare(replace(copy, manifest=manifest))
            stored.append(repo.accept(manifest, _receipt(manifest)))
        keyed_import, attached, loose, loose2 = stored
        with sessions.begin() as conn:
            shared_imports.attach_import_on(conn, attached, session_id=_session(conn))
        assert repo.discard_unclaimed(limit=1, idle_seconds=60) == 0
        with sessions.begin() as conn:
            conn.execute(shared_imports_table.update().values(prepared_at=_NOW))
        assert repo.discard_unclaimed(limit=1, idle_seconds=60) == 1
        assert repo.discard_unclaimed(limit=1, idle_seconds=60) == 1
        assert repo.discard_unclaimed(limit=1, idle_seconds=60) == 0
        for retained in (keyed_import, attached):
            assert repo.lookup(retained.manifest.request) == retained
            assert repo.read_copy(retained.manifest).files == (_BYTES,)
        for discarded in (loose, loose2):
            with pytest.raises(shared_imports.ImportGone):
                repo.lookup(discarded.manifest.request)
            with pytest.raises(ImportConflict), sessions.begin() as conn:
                shared_imports.attach_import_on(conn, discarded, session_id=_session(conn))
        with sessions.connect() as conn:
            removed = conn.execute(select(shared_imports_table).where(shared_imports_table.c.status == "DISCARDED")).all()
            assert len(removed) == 2
            assert all(row.accepted_at is not None and row.snapshot is None and row.settled_at is not None for row in removed)
            assert set(conn.scalars(select(shared_import_files_table.c.import_id))) == {
                keyed_import.manifest.import_id,
                attached.manifest.import_id,
            }

    @pytest.mark.parametrize("damage", ["manifest_hash", "request_id"])
    def test_one_unreadable_acceptance_does_not_stop_the_reclaim_of_others(self, sessions: Engine, damage: str) -> None:
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        stored = []
        for _ in range(2):
            copy = _copy(sessions)
            manifest = replace(copy.manifest, request=replace(copy.manifest.request, keyed=False))
            repo.prepare(replace(copy, manifest=manifest))
            repo.accept(manifest, _receipt(manifest))
            stored.append(manifest)
        damaged, sound = stored
        with sessions.begin() as conn:
            conn.execute(shared_imports_table.update().values(prepared_at=_NOW))
            conn.execute(
                shared_imports_table.update()
                .where(shared_imports_table.c.import_id == damaged.import_id)
                .values(prepared_at=_NOW - timedelta(days=1), **{damage: "0" * (64 if damage == "manifest_hash" else 36)})
            )
        with capture_logs() as logs:
            assert repo.discard_unclaimed(limit=2, idle_seconds=60) == 1
        assert [(entry["event"], entry["import_id"], entry["log_level"]) for entry in logs] == [
            ("shared_import_record_damaged", damaged.import_id, "error")
        ]
        with sessions.connect() as conn:
            status = dict(conn.execute(select(shared_imports_table.c.import_id, shared_imports_table.c.status)).tuples().all())
            assert status == {damaged.import_id: "ACCEPTED", sound.import_id: "DISCARDED"}
            assert conn.scalars(select(shared_import_files_table.c.import_id)).all() == [damaged.import_id]
        with pytest.raises(AuditIntegrityError):
            repo.read_copy(damaged)

    def test_expired_acceptance_or_unrecognized_recipient_is_rejected(self, sessions: Engine) -> None:
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        copy = _copy(sessions)

        class DerivedProvider(str):
            pass

        for provider in ("service", "unregistered", DerivedProvider("local")):
            with pytest.raises(AuditIntegrityError):
                replace(copy.manifest.request, auth_provider_type=provider)
        mismatch = replace(copy.manifest, request=replace(copy.manifest.request, auth_provider_type="oidc"))
        with pytest.raises(AuditIntegrityError):
            repo.prepare(replace(copy, manifest=mismatch))
        repo.prepare(copy)
        with pytest.raises(AuditIntegrityError):
            repo.accept(copy.manifest, replace(_receipt(copy.manifest), accepted_at=copy.manifest.grant.expires_at))
        assert repo.read_copy(copy.manifest) == copy

    @pytest.mark.asyncio
    async def test_creation_is_private_and_abandonment_prevents_a_late_seed(self, sessions: Engine, tmp_path: Path) -> None:
        copy = _copy(sessions)
        repository = SessionImportRepository(sessions, private_file_limit=2048)
        repository.prepare(copy)
        accepted = repository.accept(copy.manifest, _receipt(copy.manifest))
        service = SessionServiceImpl(sessions, data_dir=tmp_path, telemetry=build_sessions_telemetry(), log=structlog.get_logger())
        normal = await service.create_session("recipient", "Normal", "local")
        first = await create_session_with_cancellation_cleanup(service, "recipient", "Draft", "local", shared_import=accepted)
        second = await create_session_with_cancellation_cleanup(service, "recipient", "Draft2", "local", shared_import=accepted)
        assert [item.id for item in await service.list_sessions("recipient", "local")] == [normal.id]
        with pytest.raises(SessionNotFoundError):
            await service.get_session(first.id)
        with pytest.raises(SessionNotFoundError):
            service.get_session_for_stream(first.id)
        assert repository.orphans(limit=1, idle_seconds=60) == ()
        with sessions.begin() as conn:
            conn.execute(
                shared_import_attempts_table.update()
                .where(shared_import_attempts_table.c.session_id == str(first.id))
                .values(created_at=_NOW)
            )
        lease = await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=first.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            assert repository.orphans(limit=1, idle_seconds=60) == ()
        finally:
            await lease.close()
        assert repository.orphans(limit=1, idle_seconds=60) == (first.id,)
        with pytest.raises(ImportConflict):
            _seed(sessions, copy.manifest, first.id)
        await service.archive_session(first.id)
        state_id = _seed(sessions, copy.manifest, second.id)
        assert {item.id for item in await service.list_sessions("recipient", "local")} == {normal.id, second.id}
        assert (await service.get_session(second.id)).id == second.id
        assert not repository.abandon(accepted, second.id)
        published = repository.lookup(copy.manifest.request)
        assert published is not None and published.state_id == state_id
        assert repository.orphans(limit=1, idle_seconds=60) == ()

    def test_seed_commit_consumes_one_exact_copy_and_deletion_cannot_reopen_it(self, sessions: Engine) -> None:
        copy = _copy(sessions)
        repository = SessionImportRepository(sessions, private_file_limit=2048)
        repository.prepare(copy)
        manifest = copy.manifest
        pending = repository.lookup(manifest.request)
        assert pending is not None
        with pytest.raises(AuditIntegrityError), sessions.begin() as conn:
            shared_imports.attach_import_on(conn, pending, session_id=_session(conn))
        accepted = repository.accept(manifest, _receipt(manifest))
        with pytest.raises(AuditIntegrityError), sessions.begin() as conn:
            ensure_test_identity(conn, identity_id="another")
            shared_imports.attach_import_on(conn, accepted, session_id=_session(conn, "another"))
        with sessions.begin() as conn:
            first = _session(conn)
            shared_imports.attach_import_on(conn, accepted, session_id=first)
            second = _session(conn)
            shared_imports.attach_import_on(conn, accepted, session_id=second)
        with pytest.raises(AuditIntegrityError, match="Shared import provenance differs"):
            _seed(sessions, manifest, first, wrong_digest=True)
        with pytest.raises(AuditIntegrityError, match="Shared import provenance differs"):
            _seed(sessions, manifest, first, omit="column")
        with pytest.raises(AuditIntegrityError, match="Shared import provenance differs"):
            _seed(sessions, manifest, first, omit="record")
        assert repository.lookup(manifest.request) == accepted
        assert repository.read_copy(manifest) == copy
        state_id = _seed(sessions, manifest, first)
        with pytest.raises(ImportConflict):
            _seed(sessions, manifest, second)
        published = repository.lookup(manifest.request)
        assert published is not None and (published.session_id, published.state_id) == (first, state_id)
        with sessions.begin() as conn:
            assert conn.scalars(select(composition_states_table.c.id)).all() == [str(state_id)]
            assert conn.scalars(select(shared_import_attempts_table.c.session_id)).all() == [str(second)]
            assert conn.execute(select(shared_import_files_table)).first() is None
            assert conn.scalar(select(shared_imports_table.c.snapshot)) is None
            conn.execute(sessions_table.delete().where(sessions_table.c.id == str(first)))
        with pytest.raises(shared_imports.ImportGone):
            repository.lookup(manifest.request)
        with pytest.raises(ImportConflict), sessions.begin() as conn:
            shared_imports.attach_import_on(conn, accepted, session_id=_session(conn))

    @pytest.mark.parametrize("operation", ["resolve", "reconcile"])
    @pytest.mark.parametrize("damage", ["missing_issue", "different_issue", "acceptance"])
    def test_inconsistent_import_evidence_fails_and_preserves_the_copy(
        self, sessions: Engine, tmp_path: Path, operation: str, damage: str
    ) -> None:
        repository = SessionImportRepository(sessions, private_file_limit=2048)
        copy = _copy(sessions)
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'grants.db'}") as db:
            parent = provision_payload_root(db, tmp_path / "payloads")
            grants = ShareGrants(db, provision_share_root(db, parent))
            with db.connection() as conn:
                deadline = read_landscape_decision_time(conn) + timedelta(minutes=5)
            grant = grants.create(grant_id=uuid4().hex, scope="import", expires_at=deadline, snapshot=copy.snapshot, files=copy.files)
            manifest = replace(copy.manifest, grant=grant)
            if damage == "missing_issue":
                manifest = replace(manifest, grant=replace(grant, grant_id="unknown"))
            elif damage == "different_issue":
                manifest = replace(manifest, grant=replace(grant, expires_at=deadline + timedelta(seconds=1)))
            elif damage == "acceptance":
                with grants.hold(grant, expires_at=grant.expires_at) as held:
                    manifest = replace(manifest, import_id=held.import_id)
                    held.accept_import(import_id=held.import_id, destination_id=str(manifest.destination_id), manifest_hash="0" * 64)
            prepared = replace(copy, manifest=manifest)
            repository.prepare(prepared)
            if operation == "resolve":
                with pytest.raises(AuditIntegrityError):
                    repository.resolve(manifest, grants)
            else:
                # A later sound transfer settles; the damaged one is reported and kept.
                with grants.hold(grant, expires_at=grant.expires_at) as held:
                    following = _copy(sessions)
                    sound = replace(following.manifest, grant=grant, import_id=held.import_id)
                    repository.prepare(replace(following, manifest=sound))
                grants.close(grant)
                with capture_logs() as logs:
                    assert repository.reconcile(grants, limit=2) == 1
                assert [(entry["event"], entry["import_id"], entry["log_level"]) for entry in logs] == [
                    ("shared_import_record_damaged", manifest.import_id, "error")
                ]
                with pytest.raises(shared_imports.ImportGone):
                    repository.lookup(sound.request)
            record = repository.lookup(manifest.request)
            assert record is not None and record.status is shared_imports.ImportStatus.PREPARED
            assert repository.read_copy(manifest) == prepared

    def test_expiry_permits_definitive_release(self, sessions: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repository = SessionImportRepository(sessions, private_file_limit=2048)
        copy = _copy(sessions)
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'grants.db'}") as db:
            parent = provision_payload_root(db, tmp_path / "payloads")
            grants = ShareGrants(db, provision_share_root(db, parent))
            with db.connection() as conn:
                deadline = read_landscape_decision_time(conn) + timedelta(minutes=5)
            grant = grants.create(grant_id=uuid4().hex, scope="import", expires_at=deadline, snapshot=copy.snapshot, files=copy.files)
            with grants.hold(grant, expires_at=grant.expires_at) as held:
                manifest = replace(copy.manifest, grant=grant, import_id=held.import_id)
                prepared = replace(copy, manifest=manifest)
                repository.prepare(prepared)
                assert repository.reconcile(grants, limit=1) == 0
                assert repository.read_copy(manifest) == prepared
                monkeypatch.setattr(grant_module, "read_landscape_decision_time", lambda _: deadline)
                assert grants.cleanup(limit=1) == 1
                assert repository.reconcile(grants, limit=1) == 1
                with pytest.raises(shared_imports.ImportGone):
                    repository.lookup(manifest.request)

    def test_cleanup_proves_release_or_recovers_the_actual_acceptance(self, sessions: Engine, tmp_path: Path) -> None:
        repository = SessionImportRepository(sessions, private_file_limit=2048)
        first = _copy(sessions)
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'grants.db'}") as db:
            parent = provision_payload_root(db, tmp_path / "payloads")
            grants = ShareGrants(db, provision_share_root(db, parent))
            with db.connection() as conn:
                deadline = read_landscape_decision_time(conn) + timedelta(minutes=5)
            grant = grants.create(grant_id=uuid4().hex, scope="import", expires_at=deadline, snapshot=first.snapshot, files=first.files)
            with grants.hold(grant, expires_at=grant.expires_at) as held:
                manifest = replace(first.manifest, grant=grant, import_id=held.import_id)
                repository.prepare(replace(first, manifest=manifest))
                with pytest.raises(ImportPending):
                    repository.resolve(manifest, grants)
                assert repository.reconcile(grants, limit=1) == 0
                receipt = held.accept_import(
                    import_id=held.import_id, destination_id=str(manifest.destination_id), manifest_hash=manifest.manifest_hash
                )
            with grants.hold(grant, expires_at=grant.expires_at) as held:
                second = _copy(sessions)
                orphan = replace(second.manifest, grant=grant, import_id=held.import_id)
                repository.prepare(replace(second, manifest=orphan))
            grants.close(grant)
            assert repository.reconcile(grants, limit=1) == 1
            with sessions.connect() as conn:
                assert (
                    len(conn.scalars(select(shared_imports_table.c.import_id).where(shared_imports_table.c.status == "PREPARED")).all())
                    == 1
                )
            assert repository.reconcile(grants, limit=1) == 1
            assert repository.reconcile(grants, limit=1) == 0
            recovered = repository.lookup(manifest.request)
            assert recovered is not None and recovered.receipt == receipt
            assert repository.read_copy(manifest).files == (_BYTES,)
            with pytest.raises(shared_imports.ImportGone):
                repository.lookup(orphan.request)
            with sessions.connect() as conn:
                assert conn.scalars(select(shared_import_files_table.c.import_id)).all() == [manifest.import_id]
                assert conn.scalar(select(sessions_table.c.id)) is None

    def test_verified_stage_is_private_durable_and_owner_bound(self, sessions: Engine) -> None:
        copy = _copy(sessions)
        manifest = copy.manifest
        request = manifest.request
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        repo.prepare(copy)
        assert SessionImportRepository(sessions, private_file_limit=2048).read_copy(manifest) == copy
        with sessions.connect() as conn:
            assert conn.scalar(select(sessions_table.c.id)) is None
            assert conn.scalar(select(shared_import_files_table.c.content)) == _BYTES
            assert conn.scalar(select(shared_imports_table.c.status)) == "PREPARED"
        assert repo.lookup(replace(request, user_id="another")) is None
        assert repo.lookup(replace(request, auth_provider_type="oidc")) is None
        with pytest.raises(ImportConflict):
            repo.lookup(replace(request, token_hash="a" * 64))
        with pytest.raises(ImportConflict):
            repo.prepare(replace(copy, manifest=replace(manifest, destination_id=uuid4())))
        with pytest.raises(ImportConflict):
            repo.prepare(replace(copy, manifest=replace(manifest, import_id=uuid4().hex)))
        assert repo.read_copy(manifest) == copy

    def test_preparation_and_readback_check_the_whole_copy(self, sessions: Engine) -> None:
        copy = _copy(sessions)
        for replacement in ((), (b"changed",), (_BYTES, _BYTES)):
            with pytest.raises(AuditIntegrityError):
                replace(copy, files=replacement)
        with pytest.raises(AuditIntegrityError):
            replace(copy, snapshot=copy.snapshot + b" ")
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        repo.prepare(copy)
        with sessions.begin() as conn:
            conn.execute(shared_import_files_table.update().values(content=b"changed"))
        with pytest.raises(AuditIntegrityError):
            repo.read_copy(copy.manifest)

    def test_acceptance_requires_exact_original_grant_destination_and_copy(self, sessions: Engine) -> None:
        copy = _copy(sessions)
        repo = SessionImportRepository(sessions, private_file_limit=2048)
        repo.prepare(copy)
        manifest = copy.manifest
        receipt = _receipt(manifest)
        for candidate in (
            replace(receipt, import_id="other"),
            replace(receipt, grant_id="other"),
            replace(receipt, destination_id=str(uuid4())),
            replace(receipt, manifest_hash="b" * 64),
        ):
            with pytest.raises(AuditIntegrityError):
                repo.accept(manifest, candidate)
        accepted = repo.accept(manifest, receipt)
        assert accepted.receipt == receipt
        assert repo.accept(manifest, receipt) == accepted
        with pytest.raises(AuditIntegrityError):
            repo.accept(manifest, replace(receipt, accepted_at=receipt.accepted_at - timedelta(seconds=1)))
        assert repo.lookup(manifest.request) == accepted
        with sessions.connect() as conn:
            assert conn.scalar(select(sessions_table.c.id)) is None

    def test_current_store_has_independent_custody_and_a_bounded_cleanup_index(self, sessions: Engine) -> None:
        schema = inspect(sessions)
        assert {"shared_imports", "shared_import_files", "shared_import_attempts"} <= set(schema.get_table_names())
        assert SESSION_SCHEMA_EPOCH == 89
        assert {fk["referred_table"] for fk in schema.get_foreign_keys("shared_imports")} == {"identities"}
        assert {fk["referred_table"] for fk in schema.get_foreign_keys("shared_import_files")} == {"shared_imports"}
        assert {fk["referred_table"] for fk in schema.get_foreign_keys("shared_import_attempts")} == {"shared_imports", "sessions"}
        assert ["status", "prepared_at", "import_id"] in [index["column_names"] for index in schema.get_indexes("shared_imports")]


class TestSQLiteImportCustody(ImportCustodyCases):
    """File-backed Sessions database with independent Landscape custody."""
