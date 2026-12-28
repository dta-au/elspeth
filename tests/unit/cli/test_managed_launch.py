"""An operator's deployment lease starts before work and lasts through shutdown."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet
from elspeth.web.config import settings_from_env
from elspeth.web.enroll import enroll


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ActivationTarget:
    directory = tmp_path / "control"
    directory.mkdir()
    t = ActivationTarget(directory / "active", "primary", 1)
    for name, value in {
        "ELSPETH_ACTIVATION_RECORD": str(t.record_path),
        "ELSPETH_ACTIVATION_DEPLOYMENT": t.deployment_id,
        "ELSPETH_ACTIVATION_GENERATION": str(t.generation),
        "ELSPETH_WEB__DEPLOYMENT_TARGET": "linux-systemd",
        "ELSPETH_WEB__DEPLOYMENT_STATE_MODE": "sqlite-single",
        "ELSPETH_WEB__DATA_DIR": str(tmp_path / "data"),
        "ELSPETH_WEB__PAYLOAD_STORE_PATH": str(tmp_path / "payloads"),
        "ELSPETH_WEB__COMPARTMENT_ID": "launch-test",
        "ELSPETH_WEB__QUOTA_DEFAULT_TOKENS_PER_DAY": "1000",
        "ELSPETH_WEB__QUOTA_DEFAULT_STORAGE_BYTES": "1048576",
        "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "15",
        "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
        "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
        "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "85.0",
        "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
        "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": "0" * 64,
        "WEB_CONCURRENCY": "1",
    }.items():
        monkeypatch.setenv(name, value)
    return t


@pytest.fixture
def enrolled(target: ActivationTarget) -> ActivationTarget:
    enroll(settings_from_env(), target)
    return target


def _backup() -> BackupSet:
    return BackupSet(backup_id="restore", landscape="1" * 64, payloads="2" * 64, sessions="3" * 64, blobs="4" * 64, auth="5" * 64)


@pytest.mark.parametrize("command", [["web"], ["doctor", "deployment", "--init-schema"]])
def test_missing_record_precedes_startup_effects(target: ActivationTarget, tmp_path: Path, command: list[str]) -> None:
    with patch("uvicorn.run") as server:
        result = CliRunner().invoke(app, ["--managed", *command])
    assert result.exit_code == 1, result.output
    assert "activation" in result.output.lower()
    server.assert_not_called()
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "payloads").exists()
    assert not target.record_path.exists()


def test_web_launch_holds_control_through_server_return(enrolled: ActivationTarget) -> None:

    def serve(*args: object, **kwargs: object) -> None:
        with pytest.raises(ActivationError), enrolled.restore(_backup()):
            pytest.fail("replacement admitted during Web service")
        enrolled.require_active()

    with patch("uvicorn.run", side_effect=serve) as server:
        result = CliRunner().invoke(app, ["--managed", "web"])
    assert result.exit_code == 0, (result.output, result.exception)
    server.assert_called_once()
    with enrolled.restore(_backup()):
        pass
    with patch("uvicorn.run") as old:
        resumed = CliRunner().invoke(app, ["--managed", "web"])
    assert resumed.exit_code == 1
    old.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ELSPETH_ACTIVATION_RECORD", None),
        ("ELSPETH_ACTIVATION_DEPLOYMENT", "secondary"),
        ("ELSPETH_ACTIVATION_GENERATION", "2"),
        ("ELSPETH_ACTIVATION_GENERATION", " 1"),
        ("ELSPETH_WEB__LANDSCAPE_URL", "sqlite:///elsewhere.db"),
        ("ELSPETH_WEB__SESSION_DB_URL", "sqlite:///elsewhere.db"),
        ("WEB_CONCURRENCY", "2"),
    ],
)
def test_stale_or_incomplete_launch_does_no_work(
    enrolled: ActivationTarget, monkeypatch: pytest.MonkeyPatch, field: str, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(field)
    else:
        monkeypatch.setenv(field, value)
    with patch("uvicorn.run") as server:
        result = CliRunner().invoke(app, ["--managed", "web"])
    assert result.exit_code == 1
    server.assert_not_called()


@pytest.mark.parametrize("args", [["web"], ["--managed", "web", "--reload"], ["--managed", "web", "--auth", "local"]])
def test_guarded_service_cannot_start_bare_or_delegate_to_a_reloader(enrolled: ActivationTarget, args: list[str]) -> None:
    with patch("uvicorn.run") as server:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    server.assert_not_called()


@pytest.mark.parametrize("name", ["data/blobs", "payloads/library", "data/sessions.db", "data/auth.db", "data/runs/audit.db"])
def test_launch_refuses_missing_component_without_recreating_it(enrolled: ActivationTarget, tmp_path: Path, name: str) -> None:
    component = tmp_path / name
    component.rename(tmp_path / "offline")
    with patch("uvicorn.run") as server:
        result = CliRunner().invoke(app, ["--managed", "web"])
    assert result.exit_code == 1, result.output
    server.assert_not_called()
    assert not component.exists()


@pytest.mark.parametrize("command", ["purge", "reconcile-payloads"])
def test_refusal_precedes_launch_and_journal(enrolled: ActivationTarget, command: str) -> None:
    from elspeth.core.landscape.journal import LandscapeJournal
    from tests.fixtures.public_purge import assert_refused, tree_listing

    root = enrolled.record_path.parent.parent
    before = tree_listing(root)
    with (
        patch.object(ActivationTarget, "launch", side_effect=AssertionError("launch")),
        patch.object(LandscapeJournal, "_append_payload_locked", side_effect=AssertionError("journal")),
    ):
        assert_refused(["--managed", command, "--settings", "absent.yaml"])
    assert tree_listing(root) == before


def test_bare_app_factory_cannot_enter_a_managed_deployment(target: ActivationTarget) -> None:
    from elspeth.web.app import create_app

    with pytest.raises(ActivationError):
        create_app()
    assert not target.record_path.exists()
