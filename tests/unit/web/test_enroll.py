"""The operator command can only establish a new offline installation."""

from __future__ import annotations

import base64
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
from elspeth.web.config import WebSettings, settings_from_env


@pytest.fixture
def target(tmp_path: Path) -> ActivationTarget:
    control = tmp_path / "control"
    control.mkdir()
    return ActivationTarget(control / "active", "test", 1)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebSettings:
    for name in tuple(os.environ):
        if name.startswith(("ELSPETH_WEB__", "ELSPETH_ACTIVATION_")):
            monkeypatch.delenv(name)
    for name, value in {
        "DEPLOYMENT_TARGET": "linux-systemd",
        "DEPLOYMENT_STATE_MODE": "sqlite-single",
        "DATA_DIR": str(tmp_path / "data"),
        "COMPOSER_MAX_COMPOSITION_TURNS": "15",
        "COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
        "COMPOSER_MAX_DISCOVERY_TURNS": "10",
        "COMPOSER_TIMEOUT_SECONDS": "85.0",
        "COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
        "SHAREABLE_LINK_SIGNING_KEY": "0" * 64,
    }.items():
        monkeypatch.setenv(f"ELSPETH_WEB__{name}", value)
    return settings_from_env()


def test_operator_module_uses_pinned_environment_and_omits_local_auth_for_sso(settings: WebSettings, target: ActivationTarget) -> None:
    env = {
        **os.environ,
        "ELSPETH_ACTIVATION_RECORD": str(target.record_path),
        "ELSPETH_ACTIVATION_DEPLOYMENT": target.deployment_id,
        "ELSPETH_ACTIVATION_GENERATION": str(target.generation),
        "ELSPETH_WEB__AUTH_PROVIDER": "oidc",
        "ELSPETH_WEB__SECRET_KEY": secrets.token_hex(32),
        "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
        "ELSPETH_WEB__SSO_ISSUER": "https://identity.example.test/tenant",
        "ELSPETH_WEB__SSO_CLIENT_ID": "test-client",
        "ELSPETH_WEB__SSO_CLIENT_SECRET": "test-client-secret",
        "ELSPETH_WEB__SSO_TRANSACTION_SECRET": secrets.token_hex(32),
        "ELSPETH_WEB__PUBLIC_BASE_URL": "https://elspeth.example.test",
        "ELSPETH_WEB__COMPARTMENT_ID": "test-compartment",
        "ELSPETH_WEB__QUOTA_DEFAULT_TOKENS_PER_DAY": "1000",
        "ELSPETH_WEB__QUOTA_DEFAULT_STORAGE_BYTES": "1048576",
    }
    command = [sys.executable, "-m", "elspeth.web.enroll"]
    missing = subprocess.run(command, capture_output=True, text=True, check=False)
    assert missing.returncode == 1
    assert "ActivationError" in missing.stderr
    assert not settings.data_dir.exists()
    subprocess.run(command, env=env, check=True)
    with target.launch() as active:
        active.require_web(settings.get_session_db_url(), settings.data_dir, local_auth=False)
        assert not (settings.data_dir / "auth.db").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("DEPLOYMENT_TARGET", "default"),
        ("DEPLOYMENT_STATE_MODE", "auto"),
        ("LANDSCAPE_URL", "sqlite:///:memory:"),
        ("SESSION_DB_URL", "postgresql://example.invalid/test"),
    ],
)
def test_unqualified_configuration_never_enrolls(
    settings: WebSettings, target: ActivationTarget, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    from elspeth.web.enroll import enroll

    monkeypatch.setenv(f"ELSPETH_WEB__{field}", value)
    with pytest.raises(ActivationError):
        enroll(settings_from_env(), target)
    assert not settings.data_dir.exists()
    assert not target.record_path.exists()


@pytest.mark.parametrize("relative", ["blobs/payloads", "sessions.db-wal", "runs/audit.db-shm/subdir", "auth.db-journal"])
def test_overlapping_destinations_are_rejected_before_initialization(
    settings: WebSettings, target: ActivationTarget, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    from elspeth.web.enroll import enroll

    monkeypatch.setenv("ELSPETH_WEB__PAYLOAD_STORE_PATH", str(settings.data_dir / relative))
    with pytest.raises(ActivationError, match="disjoint"):
        enroll(settings_from_env(), target)
    assert not settings.data_dir.exists()
    assert not target.record_path.exists()


def check_empty_pair(settings: WebSettings, target: ActivationTarget) -> None:
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.payload_ledger.provisioning import require_ready_payload_root

    with LandscapeDB.from_url(settings.get_landscape_url(), create_tables=False, read_only=True) as db:
        binding = require_ready_payload_root(db, settings.get_payload_store_path())
        target.require_active().require_binding(binding)
        with db.read_only_connection() as conn:
            roots = conn.exec_driver_sql("SELECT store_id, schema_epoch, root_id FROM payload_namespaces").all()
            assert {(store, epoch) for store, epoch, _ in roots} == {(binding.store_id, 57)}
            assert len({root for _, _, root in roots}) == len(roots) == 2
            assert conn.exec_driver_sql("SELECT count(*) FROM payload_uses").scalar_one() == 0


def test_enrollment_initializes_the_whole_profile(settings: WebSettings, target: ActivationTarget) -> None:
    from elspeth.web.enroll import enroll
    from elspeth.web.local_store_admission import admit_local_stores

    enroll(settings, target)
    with target.launch() as active:
        active.require_web(settings.get_session_db_url(), settings.data_dir, local_auth=True)
        active.require_payload_root(settings.get_payload_store_path())
        active.verify_existing(landscape_url=settings.get_landscape_url())
        admit_local_stores(settings, require_current=True)
        check_empty_pair(settings, target)
        for name in ("blobs", "payloads/shares", "payloads/library"):
            assert (settings.data_dir / name).is_dir()
    with pytest.raises(ActivationError):
        enroll(settings, target)


@pytest.mark.parametrize(
    "member", ["auth.db", "runs/audit.db", "sessions.db", "blobs/file", "payloads/library/file", "payloads/shares/file"]
)
def test_enrollment_never_adopts_existing_material(settings: WebSettings, target: ActivationTarget, member: str) -> None:
    from elspeth.web.enroll import enroll

    existing = settings.data_dir / member
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"preserve")
    before = set(settings.data_dir.rglob("*"))
    with pytest.raises(ActivationError):
        enroll(settings, target)
    assert set(settings.data_dir.rglob("*")) == before
    assert existing.read_bytes() == b"preserve"
    assert not target.record_path.exists()


def test_prior_cold_installation_cannot_authorize_adoption(settings: WebSettings, target: ActivationTarget) -> None:
    from elspeth.web.enroll import enroll

    with target.provision(
        settings.get_landscape_url(),
        settings.get_payload_store_path(),
        session_url=settings.get_session_db_url(),
        data_dir=settings.data_dir,
        local_auth=True,
    ):
        settings.data_dir.mkdir()
        (settings.data_dir / "sessions.db").touch()
    prior = target.record_path.read_bytes()
    with pytest.raises(ActivationError):
        enroll(settings, target)
    assert target.record_path.read_bytes() == prior
    assert (settings.data_dir / "sessions.db").read_bytes() == b""
    assert not settings.get_payload_store_path().exists()


def test_interruption_before_directory_sync_leaves_every_service_offline(
    settings: WebSettings, target: ActivationTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elspeth.web import enroll

    def interrupt(*directories: Path) -> None:
        assert (settings.data_dir / "auth.db").is_file()
        with pytest.raises(ActivationError, match="offline"):
            target.require_active()
        raise OSError("interrupted")

    monkeypatch.setattr(enroll, "_sync_directories", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        enroll.enroll(settings, target)
    with pytest.raises(ActivationError, match="offline"):
        target.require_active()
    with pytest.raises(ActivationError, match="already provisioned"):
        enroll.enroll(settings, target)
