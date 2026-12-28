"""Offline first-account operations share the deployed Web service's stores."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from elspeth.cli import _composer_auth_provider, _deferred_identity_retirer, app
from elspeth.core.landscape.auth_audit_repository import AUTH_AUDIT_PRINCIPAL_MAX_LENGTH
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
from elspeth.web.auth.local import LocalAuthProvider
from elspeth.web.config import WebSettings, settings_from_env
from elspeth.web.enroll import enroll
from elspeth.web.managed_launch import managed_web_launch
from tests.fixtures.public_purge import _write_settings
from tests.unit.cli import test_managed_launch
from tests.unit.cli.test_web_command import _auth_event_rows, _auth_user_row

pytestmark = pytest.mark.usefixtures("dotenv_free_environment")
target = test_managed_launch.target
_USERS = ["--managed", "composer", "users"]
_BOOTSTRAP = ["bootstrap-admin", "local", "alice", "--note", "first operator"]
_PASSWORD_INPUT = "password123\npassword123\n"


@pytest.fixture
def closed_web(target: ActivationTarget, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> WebSettings:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELSPETH_WEB__REGISTRATION_MODE", "closed")
    monkeypatch.setenv("ELSPETH_WEB__DATA_DIR", str(tmp_path / "enrolled"))
    monkeypatch.setenv("ELSPETH_WEB__SESSION_DB_URL", f"sqlite:///{tmp_path / 'session-store.db'}")
    monkeypatch.setenv("ELSPETH_WEB__LANDSCAPE_URL", f"sqlite:///{tmp_path / 'landscape.db'}")
    settings = settings_from_env()
    enroll(settings, target)
    return settings


def test_managed_first_account_and_audited_bootstrap(closed_web: WebSettings, target: ActivationTarget, tmp_path: Path) -> None:
    from tests.unit.web.test_enroll import check_empty_pair

    check_empty_pair(closed_web, target)
    runner = CliRunner()
    create = LocalAuthProvider.create_user

    def create_under_lease(provider: LocalAuthProvider, *args, **kwargs):
        with pytest.raises(ActivationError), target.restore(test_managed_launch._backup()):
            pytest.fail("replacement admitted during local account creation")
        return create(provider, *args, **kwargs)

    with patch("elspeth.cli._load_dotenv", side_effect=AssertionError("unexpected dotenv")):
        with patch.object(LocalAuthProvider, "create_user", create_under_lease):
            added = runner.invoke(app, [*_USERS, "add", "alice"], input=_PASSWORD_INPUT)
        assert added.exit_code == 0, (added.output, added.exception)
        assert _auth_user_row(closed_web.data_dir / "auth.db", "alice") == ("alice", None, 1)
        invalid = runner.invoke(app, [*_USERS, *_BOOTSTRAP, "--quota-storage-bytes", "1000"])
        assert invalid.exit_code == 2 and "go together" in invalid.output
        first = runner.invoke(app, [*_USERS, *_BOOTSTRAP])
        assert first.exit_code == 0, (first.output, first.exception)
        repeat = runner.invoke(app, [*_USERS, *_BOOTSTRAP])
        assert repeat.exit_code == 1 and "already exists" in repeat.output
    events = _auth_event_rows(closed_web.get_landscape_url())
    assert [row.event_type for row in events] == ["identity_activated", "role_granted"]
    assert json.loads(events[0].metadata_json)["note"] == "first operator"
    assert not (tmp_path / "data").exists()
    assert not (closed_web.data_dir / "sessions.db").exists()
    with target.restore(test_managed_launch._backup()):
        pass


@pytest.mark.parametrize(
    "args",
    [
        ["add", "alice", "--auth-db", "other"],
        ["add", "alice", "--data-dir", "other"],
        [*_BOOTSTRAP, "--session-db-url", "sqlite:///other"],
        [*_BOOTSTRAP, "--landscape-url", "sqlite:///other"],
        [*_BOOTSTRAP, "--data-dir", "other"],
        ["bootstrap-admin", "oidc", "alice", "--note", "first operator"],
        ["remove", "alice", "--reason", "unavailable", "--yes"],
    ],
)
def test_managed_account_commands_refuse_other_targets_and_operations(closed_web: WebSettings, tmp_path: Path, args: list[str]) -> None:
    runner = CliRunner()
    added = runner.invoke(app, [*_USERS, "add", "alice"], input=_PASSWORD_INPUT)
    assert added.exit_code == 0, (added.output, added.exception)
    result = runner.invoke(app, [*_USERS, *args], input=_PASSWORD_INPUT)
    assert result.exit_code == 1 and "managed" in result.output.lower(), (result.output, result.exception)
    assert not (tmp_path / "other").exists()
    assert _auth_user_row(closed_web.data_dir / "auth.db", "alice") == ("alice", None, 1)
    assert not _auth_event_rows(closed_web.get_landscape_url())


def test_managed_bootstrap_requires_a_local_account(closed_web: WebSettings) -> None:
    result = CliRunner().invoke(app, [*_USERS, *_BOOTSTRAP])
    assert result.exit_code == 1 and "account" in result.output.lower(), (result.output, result.exception)
    assert not _auth_event_rows(closed_web.get_landscape_url())


@pytest.mark.parametrize("username", ["x" * (AUTH_AUDIT_PRINCIPAL_MAX_LENGTH + 1), " \u200b"], ids=["oversized", "invisible"])
@pytest.mark.parametrize("field", ["add", "subject", "alias"])
def test_managed_setup_refuses_invalid_local_names_before_writes(closed_web: WebSettings, username: str, field: str) -> None:
    auth_db = closed_web.data_dir / "auth.db"
    if field == "add":
        args = ["add", username]
    else:
        # Model an already provisioned credential, independently of CLI admission.
        subject = username if field == "subject" else "alice"
        with managed_web_launch():
            accounts = _composer_auth_provider(
                auth_db,
                retire_identity=_deferred_identity_retirer(closed_web.get_session_db_url(), closed_web.get_landscape_url()),
            )
            accounts.create_user(subject, "password123", display_name="Alice")
        args = ["bootstrap-admin", "local", subject, "--note", "first operator", "--username", "alice" if field == "subject" else username]
    result = CliRunner().invoke(app, [*_USERS, *args], input=_PASSWORD_INPUT)
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert "username" in result.output.lower()
    if field == "add":
        assert _auth_user_row(auth_db, username) is None
    assert not _auth_event_rows(closed_web.get_landscape_url())


@pytest.mark.asyncio
async def test_managed_boundary_username_can_sign_in_and_list_accounts(closed_web: WebSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from elspeth.web.app import create_app

    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_BOOT_PROBE_ENABLED", "false")
    monkeypatch.setenv("ELSPETH_WEB__SECRET_KEY", "1" * 64)
    username = "é" * AUTH_AUDIT_PRINCIPAL_MAX_LENGTH
    runner = CliRunner()
    added = runner.invoke(app, [*_USERS, "add", username], input=_PASSWORD_INPUT)
    assert added.exit_code == 0, (added.output, added.exception)
    first = runner.invoke(app, [*_USERS, "bootstrap-admin", "local", username, "--note", "first operator"])
    assert first.exit_code == 0, (first.output, first.exception)
    with managed_web_launch() as settings:
        assert settings.data_dir == closed_web.data_dir
        assert settings.registration_mode == "closed" and settings.dev_admin_user is None
        web = create_app()
        async with (
            LifespanManager(web, startup_timeout=60, shutdown_timeout=60),
            AsyncClient(transport=ASGITransport(app=web), base_url="http://test") as client,
        ):
            login = await client.post("/api/auth/login", json={"username": username, "password": "password123"})
            assert login.status_code == 200
            users = await client.get("/api/auth/admin/users", headers={"Authorization": f"Bearer {login.json()['access_token']}"})
            assert users.status_code == 200
            assert [user["user_id"] for user in users.json()["users"]] == [username]


@pytest.mark.parametrize("change", ["stale", "sessions", "missing-auth", "bare", "dotenv"])
def test_account_creation_requires_current_admission(closed_web: WebSettings, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    args = [*_USERS, "add", "alice"]
    auth = closed_web.data_dir / "auth.db"
    if change == "stale":
        monkeypatch.setenv("ELSPETH_ACTIVATION_GENERATION", "2")
    elif change == "sessions":
        monkeypatch.setenv("ELSPETH_WEB__SESSION_DB_URL", "sqlite:///other")
    elif change == "missing-auth":
        auth.rename("offline.db")
    elif change == "bare":
        args.remove("--managed")
    else:
        Path(".env").write_text("ELSPETH_WEB__DATA_DIR=other\n")
        args[1:1] = ["--env-file", ".env"]
    result = CliRunner().invoke(app, args, input=_PASSWORD_INPUT)
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    if change == "missing-auth":
        assert not auth.exists()
    else:
        assert _auth_user_row(auth, "alice") is None
    assert not Path("other").exists()


def test_nonlocal_web_does_not_create_a_local_account_store(
    target: ActivationTarget, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "AUTH_PROVIDER": "oidc",
        "SSO_ISSUER": "https://issuer.example.test",
        "SSO_CLIENT_ID": "test-client",
        "SSO_CLIENT_SECRET": "test-client-secret",
        "SSO_TRANSACTION_SECRET": "0" * 64,
        "PUBLIC_BASE_URL": "https://elspeth.example.test",
    }.items():
        monkeypatch.setenv(f"ELSPETH_WEB__{name}", value)
    settings = settings_from_env()
    enroll(settings, target)
    result = CliRunner().invoke(app, [*_USERS, "add", "alice"], input=_PASSWORD_INPUT)
    assert result.exit_code == 1 and "local authentication" in result.output.lower(), (result.output, result.exception)
    assert not (settings.data_dir / "auth.db").exists()


def test_purge_refuses_before_local_storage_checks(closed_web: WebSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _write_settings(tmp_path, "sqlite", closed_web.get_payload_store_path())
    monkeypatch.setenv("PURGE_TEST_URL", closed_web.get_landscape_url())
    (closed_web.data_dir / "auth.db").chmod(0o644)
    result = CliRunner().invoke(app, ["--managed", "purge", "--dry-run", "--settings", str(settings)])
    assert result.exit_code == 2 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert result.stderr == "Payload cleanup is unavailable in this build, so no files were removed.\n"
    assert "Traceback" not in result.output


@pytest.mark.parametrize("fault", ["unknown-setting", "missing-key", "local-schema"])
def test_purge_refuses_before_web_setup(closed_web: WebSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    backend = "sqlcipher" if fault == "missing-key" else "sqlite"
    settings = _write_settings(tmp_path, backend, closed_web.get_payload_store_path())
    monkeypatch.setenv("PURGE_TEST_URL", closed_web.get_landscape_url())
    if fault == "unknown-setting":
        monkeypatch.setenv("ELSPETH_WEB__UNRECOGNIZED_KEY", "private-value")
    elif fault == "missing-key":
        monkeypatch.delenv("ELSPETH_AUDIT_KEY", raising=False)
    else:
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(closed_web.data_dir / "auth.db")) as conn, conn:
            conn.execute("CREATE TABLE unrelated (item TEXT)")
    with patch("elspeth.cli.load_settings") as load:
        result = CliRunner().invoke(app, ["--managed", "purge", "--yes", "--settings", str(settings)])
        load.assert_not_called()
    assert result.exit_code == 2 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert result.stderr == "Payload cleanup is unavailable in this build, so no files were removed.\n"
    assert "Traceback" not in result.output and "private-value" not in result.output
