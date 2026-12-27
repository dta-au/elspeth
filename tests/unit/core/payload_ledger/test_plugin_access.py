"""A plugin's reads take a verified hold and report only documented payload errors."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import insert

from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import run_attributions_table
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.unit.core.landscape.test_call_payload_publication import _Run, _run
from tests.unit.core.payload_ledger.test_inspection import _admit
from tests.unit.core.payload_ledger.test_runtime import promoted

_CONTENT = b"registered bytes"
_DIGEST = sha256(_CONTENT).hexdigest()


def _resumed(run: _Run) -> RunPayloadStore:
    return RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)


def _file(root: Path) -> Path:
    (path,) = [path for path in (root / "payloads").rglob("*") if path.is_file() and path.name == _DIGEST]
    return path


@pytest.mark.parametrize("method", ["retrieve", "retrieve_bounded", "exists"])
def test_plugin_port_holds_a_registered_payload_that_its_run_store_has_not_read(tmp_path: Path, method: str) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        assert run.store.store(_CONTENT) == _DIGEST
        cold = _resumed(run)
        # The engine's own reads must still name the publication that they rely on.
        with pytest.raises(PayloadAuthorityError, match="No verified payload hold"):
            cold.retrieve(_DIGEST)
        port = PluginPayloadStore(cold)
        if method == "exists":
            assert port.exists(_DIGEST) is True
        else:
            read = port.retrieve(_DIGEST) if method == "retrieve" else port.retrieve_bounded(_DIGEST, max_bytes=1024)
            assert read == _CONTENT
        assert port.retrieve_bounded(_DIGEST, max_bytes=3) is None
        assert cold.retrieve(_DIGEST) == _CONTENT


def _assert_web_user_scope(db: LandscapeDB, root: Path) -> None:
    assert _admit(db, root, "owner-run", _CONTENT) == _DIGEST
    with db.write_connection() as conn:
        conn.execute(
            insert(run_attributions_table).values(
                run_id="owner-run",
                recorded_at=datetime.now(UTC),
                initiated_by_user_id="owner",
                auth_provider_type="local",
            )
        )
    reader_context = RunPayloadContext.stage(db, root=root, run_id="reader-run")
    reader_token = promoted(reader_context)

    base = RunPayloadPolicy.for_storage(shared=False)
    owner = replace(base, read_user_id="owner", read_auth_provider_type="local")
    reader = replace(base, read_user_id="reader", read_auth_provider_type="local")
    reader_file = replace(reader, read_content_hashes=frozenset({_DIGEST}))
    owner_port = PluginPayloadStore(RunPayloadStore.resume(db, binding=reader_context.store.binding, token=reader_token, policy=owner))
    reader_port = PluginPayloadStore(RunPayloadStore.resume(db, binding=reader_context.store.binding, token=reader_token, policy=reader))
    reader_file_port = PluginPayloadStore(
        RunPayloadStore.resume(db, binding=reader_context.store.binding, token=reader_token, policy=reader_file)
    )
    command_line_port = PluginPayloadStore(
        RunPayloadStore.resume(db, binding=reader_context.store.binding, token=reader_token, policy=base)
    )

    assert owner_port.retrieve(_DIGEST) == _CONTENT
    assert reader_file_port.retrieve(_DIGEST) == _CONTENT
    assert command_line_port.retrieve(_DIGEST) == _CONTENT
    with pytest.raises(PayloadNotFoundError):
        reader_port.retrieve(_DIGEST)
    with pytest.raises(PayloadNotFoundError):
        reader_port.retrieve("a" * 64)


def test_plugin_port_applies_web_user_scope(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'run.db'}") as db:
        _assert_web_user_scope(db, tmp_path / "payloads")


@pytest.mark.parametrize("reference", ["a" * 64, "n/a", "", _DIGEST.upper()])
def test_plugin_port_reports_an_unknown_reference_as_a_miss(tmp_path: Path, reference: str) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        port = PluginPayloadStore(run.store)
        with pytest.raises(PayloadNotFoundError):
            port.retrieve(reference)
        with pytest.raises(PayloadNotFoundError):
            port.retrieve_bounded(reference, max_bytes=1)
        assert port.exists(reference) is False


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_plugin_port_never_reports_a_storage_fault_as_a_miss(tmp_path: Path, cold: bool, damage: str) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        path = _file(tmp_path)
        path.chmod(0o600)
        if damage == "corrupt":
            path.write_bytes(b"X" * len(_CONTENT))
        else:
            path.unlink()
        port = PluginPayloadStore(_resumed(run) if cold else run.store)
        with pytest.raises((IntegrityError, PayloadLedgerError)):
            port.retrieve(_DIGEST)
