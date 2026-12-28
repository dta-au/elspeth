"""Plugin reads check registration, scope and consuming run membership."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.payload_calls import _Run, _run
from tests.fixtures.run_payload_admission import active_run_payload

_CONTENT = b"registered bytes"
_DIGEST = sha256(_CONTENT).hexdigest()


def _resumed(run: _Run) -> RunPayloadStore:
    return RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)


def _file(root: Path) -> Path:
    (path,) = [path for path in (root / "payloads").rglob("*") if path.is_file() and path.name == _DIGEST]
    return path


@pytest.mark.parametrize("method", ["retrieve", "retrieve_bounded", "exists"])
def test_plugin_registers_undeclared_reads_before_return(tmp_path: Path, method: str) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        supplier = active_run_payload(run.db, run.store.binding.root, "supplier")
        assert supplier.store(_CONTENT) == _DIGEST
        cold = _resumed(run)
        with pytest.raises(PayloadNotFoundError):
            cold.retrieve(_DIGEST)
        port = PluginPayloadStore(cold)
        assert port.retrieve_bounded(_DIGEST, max_bytes=3) is None
        with pytest.raises(PayloadNotFoundError):
            cold.retrieve(_DIGEST)
        if method == "exists":
            assert port.exists(_DIGEST) is True
        else:
            read = port.retrieve(_DIGEST) if method == "retrieve" else port.retrieve_bounded(_DIGEST, max_bytes=1024)
            assert read == _CONTENT
        with run.db.read_only_connection() as conn:
            assert conn.execute(select(uses).where(uses.c.owner_id == run.token.run_id, uses.c.digest == _DIGEST)).one() == (
                "parent",
                "RUN",
                run.token.run_id,
                "CONTENT",
                "",
                _DIGEST,
            )
        assert _resumed(run).retrieve(_DIGEST) == _CONTENT


def _assert_web_user_scope(db: LandscapeDB, root: Path) -> None:
    base = RunPayloadPolicy()
    owner = replace(base, read_user_id="owner", read_auth_provider_type="local")
    reader = replace(owner, read_user_id="reader")
    assert active_run_payload(db, root, "supplier", policy=owner).store(_CONTENT) == _DIGEST
    for name, policy in (("same", owner), ("visible", replace(reader, read_content_hashes=frozenset({_DIGEST}))), ("cli", base)):
        assert PluginPayloadStore(active_run_payload(db, root, name, policy=policy)).retrieve(_DIGEST) == _CONTENT
    for name, policy in (("foreign", reader), ("provider", replace(owner, read_auth_provider_type="oidc"))):
        port = PluginPayloadStore(active_run_payload(db, root, name, policy=policy))
        with patch.object(files, "read", side_effect=AssertionError("denied before I/O")):
            for digest in (_DIGEST, "a" * 64):
                with pytest.raises(PayloadNotFoundError):
                    port.retrieve(digest)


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
