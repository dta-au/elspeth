"""Tests for CLI output directory preflight."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from elspeth.cli import _ensure_output_directories
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.config import ElspethSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_store import FilesystemPayloadStore


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are required for this regression")
def test_cli_leaves_root_creation_to_owner_only_provisioner_under_permissive_umask(tmp_path: Path) -> None:
    payload_path = tmp_path / "payloads"
    config = ElspethSettings(
        sources={"primary": {"plugin": "csv", "on_success": "output"}},
        sinks={"output": {"plugin": "json", "on_write_failure": "discard"}},
        landscape={"url": f"sqlite:///{tmp_path / 'state' / 'audit.db'}"},
        payload_store={"base_path": payload_path},
    )

    previous_umask = os.umask(0o002)
    try:
        errors = _ensure_output_directories(config)
        assert not payload_path.exists()
        with LandscapeDB.from_url(config.landscape.url) as db:
            provision_payload_root(db, payload_path)
    finally:
        os.umask(previous_umask)

    assert errors == []
    assert stat.S_IMODE(payload_path.stat().st_mode) == 0o700
    FilesystemPayloadStore(payload_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX O_NOFOLLOW semantics are required for this regression")
def test_cli_provisioning_does_not_chmod_raced_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload_path = tmp_path / "payloads"
    victim_path = tmp_path / "victim"
    victim_path.write_text("preserve my permissions", encoding="utf-8")
    victim_path.chmod(0o644)
    config = ElspethSettings(
        sources={"primary": {"plugin": "csv", "on_success": "output"}},
        sinks={"output": {"plugin": "json", "on_write_failure": "discard"}},
        landscape={"url": f"sqlite:///{tmp_path / 'state' / 'audit.db'}"},
        payload_store={"base_path": payload_path},
    )
    original_mkdir = os.mkdir

    def mkdir_then_swap(path: Path, *args: object, **kwargs: object) -> None:
        original_mkdir(path, *args, **kwargs)
        if path == payload_path:
            path.rmdir()
            path.symlink_to(victim_path)

    errors = _ensure_output_directories(config)
    assert not errors
    with LandscapeDB.from_url(config.landscape.url) as db:
        monkeypatch.setattr(os, "mkdir", mkdir_then_swap)
        with pytest.raises(PayloadLedgerError):
            provision_payload_root(db, payload_path)
    assert payload_path.is_symlink()
    assert stat.S_IMODE(victim_path.stat().st_mode) == 0o644
