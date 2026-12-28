"""Real Web preflight across a fresh worker, a partial copy and a PREPARED header."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import payload_namespaces_table, payload_store_identity_table, payload_uses_table
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.web.execution.service import _stage_web_payloads
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _PERMIT, WEB_POLICY, promoted

_SHARED = b"same content"
_DISTINCT = b"other content"
_FIRST = PayloadAssociation(f"web_blob:{UUID(int=1)}", sha256(_SHARED).hexdigest(), True)
_TWIN = replace(_FIRST, field_name=f"web_blob:{UUID(int=2)}")
_OTHER = PayloadAssociation(f"web_blob:{UUID(int=3)}", sha256(_DISTINCT).hexdigest(), True)
_ROLES = (_FIRST, _TWIN, _OTHER)
_POLICY = replace(
    RunPayloadPolicy.for_storage(shared=True),
    read_user_id=WEB_POLICY.read_user_id,
    read_auth_provider_type=WEB_POLICY.read_auth_provider_type,
)


def _stage(db: LandscapeDB, root: Path, roles: tuple[PayloadAssociation, ...] = _ROLES) -> RunPayloadContext:
    return _stage_web_payloads(db, root=root, run_id=_PERMIT.run_id, permit=_PERMIT, expected_blobs=roles, policy=_POLICY)


def test_mismatched_run_is_refused_before_provisioning(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    root = tmp_path / "unprovisioned"
    with pytest.raises(AuditIntegrityError, match="different runs"):
        _stage_web_payloads(ledger_db, root=root, run_id="another-run", permit=_PERMIT, expected_blobs=_ROLES, policy=_POLICY)
    assert not root.exists()
    with ledger_db.read_only_connection() as conn:
        assert conn.execute(select(payload_store_identity_table)).first() is None
        assert conn.execute(select(payload_namespaces_table)).first() is None


def test_fresh_run_without_permit_stages_only_under_the_requested_root(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    root = tmp_path / "configured"
    stage = _stage_web_payloads(ledger_db, root=root, run_id="fresh", permit=None, expected_blobs=(_FIRST,), policy=_POLICY)
    assert stage.run_id == "fresh"
    assert stage.store.binding == require_ready_payload_root(ledger_db, root)
    assert stage.store.policy is _POLICY
    assert not stage.associations
    key = stage.store.store_as(_SHARED, field_name=_FIRST.field_name, critical=True)
    assert (root / key[:2] / key).read_bytes() == _SHARED
    assert stage.associations == (_FIRST,)


def test_web_retry_restores_both_blob_ids_then_reopens_the_exact_prepared_header(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    root = tmp_path / "mounted"
    stage = _stage(ledger_db, root)
    assert stage.store.store_as(_SHARED, field_name=_FIRST.field_name, critical=True) == _FIRST.sha256
    with LandscapeDB.from_url(str(ledger_db.engine.url), create_tables=False) as worker:
        retry = _stage(worker, root, (_OTHER, _TWIN, _FIRST))
        assert retry.store.policy is _POLICY and retry.associations == ()
        for role, data in ((_OTHER, _DISTINCT), (_TWIN, _SHARED), (_FIRST, _SHARED)):
            assert retry.store.store_as(data, field_name=role.field_name, critical=True) == role.sha256
        prepared = retry.admission
        assert prepared.inputs == _ROLES
        token = promoted(retry, permit=_PERMIT)

    record = RunStartAdmissionRepository(ledger_db).observe(_PERMIT)
    assert record is not None and record.state is RunStartAdmissionState.PREPARED
    recovered = _stage(ledger_db, root)
    assert recovered.admission == prepared
    assert recovered.associations == _ROLES
    assert recovered.store.authority.token is None
    with ledger_db.read_only_connection() as conn:
        assert set(conn.execute(select(payload_uses_table))) == {
            ("parent", "RUN", _PERMIT.run_id, purpose, "", role.sha256) for purpose in ("SUPPLIED", "CONTENT") for role in _ROLES
        }
    assert recovered.activate(token=token, prepared_permit=_PERMIT).retrieve(_FIRST.sha256) == _SHARED
    renamed = replace(_TWIN, field_name=f"web_blob:{UUID(int=4)}")
    changed = replace(_TWIN, sha256=_OTHER.sha256)
    for wrong in (renamed, changed):
        with pytest.raises(PayloadAdmissionError, match="blob roles"):
            _stage(ledger_db, root, (_FIRST, wrong, _OTHER))
    assert _stage(ledger_db, root).admission == prepared


def test_retry_checks_the_actual_bytes_before_skipping_an_admitted_blob(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    root = tmp_path / "mounted"
    stage = _stage(ledger_db, root)
    for role, data in zip(_ROLES, (_SHARED, _SHARED, _DISTINCT), strict=True):
        stage.store.store_as(data, field_name=role.field_name, critical=True)
    token = promoted(stage, permit=_PERMIT)
    key = _FIRST.sha256
    (root / key[:2] / key).write_bytes(b"lost content")
    with pytest.raises(IntegrityError):
        _stage(ledger_db, root).activate(token=token, prepared_permit=_PERMIT)
    record = RunStartAdmissionRepository(ledger_db).observe(_PERMIT)
    assert record is not None and record.state is RunStartAdmissionState.PREPARED
