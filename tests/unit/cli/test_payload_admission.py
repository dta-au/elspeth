"""Cold CLI admission checks are advisory. The engine owns the write-side fence."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select, update
from typer.testing import CliRunner

from elspeth import cli, managed
from elspeth.cli import app, bootstrap_and_run
from elspeth.cli_payload import payload_policy
from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.config import LandscapeSettings, PayloadStoreSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.provisioning import POPULATED_ROOT_MESSAGE, require_ready_payload_root
from elspeth.engine.bootstrap import resolve_preflight
from tests.integration.cli.test_cli import _make_jsonl_settings
from tests.unit.cli.test_export_resume_command import _make_landscape_db_with_run, _write_settings


def test_payload_storage_flag_has_an_explicit_operational_effect() -> None:
    assert not payload_policy(PayloadStoreSettings()).reopen_policy.shared
    assert payload_policy(PayloadStoreSettings(shared=True)).reopen_policy.shared
    for invalid in ("true", 1, None):
        with pytest.raises(ValidationError):
            PayloadStoreSettings.model_validate({"shared": invalid})


@pytest.mark.parametrize("encrypted", [False, True])
def test_cold_landscape_admission_never_creates_or_bootstraps_storage(tmp_path: Path, encrypted: bool) -> None:
    if encrypted:
        pytest.importorskip("sqlcipher3")
    db_path = tmp_path / "cold.db"
    url = f"sqlite:///{db_path}"
    key = "synthetic-check-only" if encrypted else None
    with LandscapeDB.checked_existing_or_empty(url, passphrase=key) as fresh:
        assert fresh is None
    assert not db_path.exists()
    db_path.touch()
    with LandscapeDB.checked_existing_or_empty(url, passphrase=key) as pristine:
        assert pristine is None
    assert db_path.read_bytes() == b""
    with LandscapeDB.from_url(url, passphrase=key):
        pass
    with LandscapeDB.checked_existing_or_empty(url, passphrase=key) as existing:
        assert existing is not None and existing.is_read_only
        with pytest.raises(RuntimeError, match="read-only"), existing.write_connection():
            pytest.fail("Cold Landscape allowed a write transaction")


@pytest.mark.parametrize("entry", ["run", "bootstrap"])
@pytest.mark.parametrize("problem", ["populated", "backend"])
def test_bad_root_refused_before_preflight_or_db_creation(tmp_path: Path, entry: str, problem: str) -> None:
    settings = _make_jsonl_settings(tmp_path)
    root = tmp_path / "payloads"
    if problem == "populated":
        (root / "unidentified").write_bytes(b"preserve")
        message = POPULATED_ROOT_MESSAGE
    else:
        raw = yaml.safe_load(settings.read_text())
        raw["payload_store"]["backend"] = "unknown"
        settings.write_text(yaml.safe_dump(raw))
        message = "Unsupported payload store backend"
    with patch("elspeth.engine.bootstrap.resolve_preflight", wraps=resolve_preflight) as preflight:
        if entry == "run":
            result = CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
            assert result.exit_code == 1, result.output
            assert message in result.output
        else:
            with pytest.raises((PayloadLedgerError, ValueError)) as refused:
                bootstrap_and_run(settings)
            assert message in str(refused.value)
        preflight.assert_not_called()
    assert not (tmp_path / "landscape.db").exists()
    assert not (tmp_path / "output.jsonl").exists()
    if problem == "populated":
        assert list(root.iterdir()) == [root / "unidentified"]
        assert (root / "unidentified").read_bytes() == b"preserve"


@pytest.mark.parametrize("entry", ["run", "bootstrap"])
def test_one_run_identity_precedes_dependency_execution(tmp_path: Path, entry: str) -> None:
    settings = _make_jsonl_settings(tmp_path)
    raw = yaml.safe_load(settings.read_text())
    raw["payload_store"]["shared"] = True
    settings.write_text(yaml.safe_dump(raw))
    order: list[str] = []

    def issue_id() -> str:
        order.append("id")
        return "fixed-cli-run"

    def check_preflight(*args, **kwargs):
        order.append("preflight")
        return resolve_preflight(*args, **kwargs)

    with (
        patch("elspeth.cli.generate_id", issue_id),
        patch("elspeth.engine.bootstrap.resolve_preflight", check_preflight),
        patch("elspeth.cli.payload_policy", wraps=payload_policy) as select_policy,
    ):
        if entry == "run":
            result = CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
            assert result.exit_code == 0, result.output
        else:
            assert bootstrap_and_run(settings).run_id == "fixed-cli-run"
    assert order == ["id", "preflight"]
    select_policy.assert_called_once()
    assert select_policy.call_args.args[0].shared is True
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False, read_only=True) as db:
        require_ready_payload_root(db, tmp_path / "payloads")
        with db.engine.connect() as conn:
            row = conn.execute(select(runs_table.c.run_id, runs_table.c.payload_generation)).one()
            assert row.run_id == "fixed-cli-run"
            assert row.payload_generation is not None


def _nonlive_settings(tmp_path: Path, mode: RunMode, *, marked: bool) -> Path:
    settings = _make_jsonl_settings(tmp_path)
    (tmp_path / "data.csv").write_text("id,name\n")
    raw = yaml.safe_load(settings.read_text())
    raw["concurrency"] = {"max_workers": 1}
    settings.write_text(yaml.safe_dump(raw))
    source = bootstrap_and_run(settings)
    if marked:
        with LandscapeDB.from_url(raw["landscape"]["url"], create_tables=False) as db, db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == source.run_id).values(payloads_purged_at=datetime.now(UTC)))
    raw.update(run_mode=mode.value, replay_from=source.run_id)
    settings.write_text(yaml.safe_dump(raw))
    return settings


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("command", ["run", "validate", "bootstrap"])
@pytest.mark.parametrize("problem", ["marked", "missing"])
def test_nonlive_refuses_unusable_source_before_loading_secrets(tmp_path: Path, mode: RunMode, command: str, problem: str) -> None:
    settings = _nonlive_settings(tmp_path, mode, marked=problem == "marked")
    if problem == "missing":
        (tmp_path / "payloads").rename(tmp_path / "moved")
    with patch("elspeth.cli.load_secrets_from_config", side_effect=AssertionError("secret loader reached")) as secrets:
        if command == "bootstrap":
            with pytest.raises(PayloadLedgerError):
                bootstrap_and_run(settings)
        else:
            args = ["--no-dotenv", command, "-s", str(settings)]
            if command == "run":
                args.append("--execute")
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 1, result.output
            assert "payload" in result.output.lower()
        secrets.assert_not_called()
    assert (tmp_path / "payloads").exists() == (problem == "marked")
    with (
        LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False, read_only=True) as db,
        db.engine.connect() as conn,
    ):
        assert conn.scalars(select(runs_table.c.run_id)).one() == yaml.safe_load(settings.read_text())["replay_from"]


def test_explain_never_reads_from_unbound_root(tmp_path: Path) -> None:
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    raw = yaml.safe_load(settings.read_text())
    db_url = raw["landscape"]["url"]
    with LandscapeDB.from_url(db_url, create_tables=False, read_only=True) as db:
        row = RecorderFactory.read_only(db).query.get_rows(run_id)[0]
    root = tmp_path / "payloads"
    root.rename(tmp_path / "moved")
    with patch("elspeth.core.payload_store.FilesystemPayloadStore", side_effect=AssertionError("mutating constructor")):
        result = CliRunner().invoke(
            app,
            [
                "--no-dotenv",
                "explain",
                "--run",
                run_id,
                "--row",
                row.row_id,
                "-s",
                str(settings),
                "-d",
                str(tmp_path / "landscape.db"),
                "--no-tui",
            ],
        )
    assert result.exit_code == 1, result.output
    assert "payload" in result.output.lower()
    assert not root.exists()


@pytest.mark.parametrize("flags", [[], ["--execute"]])
def test_marked_resume_refuses_before_loading_secrets(tmp_path: Path, flags: list[str]) -> None:
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(payloads_purged_at=datetime.now(UTC)))
    with patch("elspeth.cli.load_secrets_from_config", side_effect=AssertionError("secret loader reached")) as secrets:
        result = CliRunner().invoke(app, ["resume", run_id, "-s", str(settings), "--format", "json", *flags])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["reason"] == "payloads_purged"
    secrets.assert_not_called()


@pytest.mark.parametrize("named_by", ["variable", "capitals"])
@pytest.mark.parametrize("marked", ["used", "other"])
def test_the_early_check_of_a_resume_reads_the_database_that_the_resume_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_by: str, marked: str
) -> None:
    """The run is recorded in two databases, and its payloads were purged according to one of them."""
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    used = tmp_path / "landscape.db"
    other = tmp_path / "other.db"
    with sqlite3.connect(used) as recorded, sqlite3.connect(other) as copy:
        recorded.backup(copy)
    config = yaml.safe_load(settings.read_text())
    if named_by == "variable":
        config["landscape"]["url"] = f"sqlite:///{other}"
        monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", f"sqlite:///{used}")
    else:
        monkeypatch.chdir(tmp_path)  # A file without a section names the database in ./data.
        (tmp_path / "data").mkdir()
        other = other.rename(tmp_path / "data" / "audit.db")
        config["LANDSCAPE"] = config.pop("landscape")
    settings.write_text(yaml.dump(config))
    path = used if marked == "used" else other
    with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(payloads_purged_at=datetime.now(UTC)))
    with patch("elspeth.cli.load_secrets_from_config", return_value=[]) as secrets:
        result = CliRunner().invoke(app, ["resume", run_id, "-s", str(settings), "--format", "json"])
    assert result.exit_code == 1, result.output
    assert secrets.called == (marked == "other")
    assert ("payloads_purged" in result.stderr) == (marked == "used")


def test_the_early_check_of_a_resume_leaves_a_database_that_a_secret_names_to_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    config = yaml.safe_load(settings.read_text())
    url = config["landscape"]["url"]
    with sqlite3.connect(tmp_path / "landscape.db") as recorded, sqlite3.connect(tmp_path / "other.db") as copy:
        recorded.backup(copy)
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'other.db'}", create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(runs_table).values(payloads_purged_at=datetime.now(UTC)))
    config["landscape"]["url"] = f"sqlite:///{tmp_path / 'other.db'}"
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"ELSPETH_LANDSCAPE__URL": "audit-url"},
    }
    settings.write_text(yaml.dump(config))
    monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", "")
    monkeypatch.delenv("ELSPETH_LANDSCAPE__URL")

    def load(_config: object) -> list[object]:
        monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", url)
        return []

    with patch("elspeth.cli.load_secrets_from_config", side_effect=load) as secrets:
        result = CliRunner().invoke(app, ["resume", run_id, "-s", str(settings), "--format", "json"])
    secrets.assert_called_once()
    assert result.exit_code == 1, result.output
    assert "payloads_purged" not in result.stderr


def test_the_early_check_of_a_resume_leaves_a_payload_folder_that_a_secret_names_to_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed deployment has one payload folder. The settings file names another one until the secret is loaded."""
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    config = yaml.safe_load(settings.read_text())
    folder = config["payload_store"]["base_path"]
    config["payload_store"]["base_path"] = str(tmp_path / "another")
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"ELSPETH_PAYLOAD_STORE__BASE_PATH": "payload-folder"},
    }
    settings.write_text(yaml.dump(config))
    monkeypatch.setenv("ELSPETH_PAYLOAD_STORE__BASE_PATH", "")
    monkeypatch.delenv("ELSPETH_PAYLOAD_STORE__BASE_PATH")

    def load(_config: object) -> list[object]:
        monkeypatch.setenv("ELSPETH_PAYLOAD_STORE__BASE_PATH", folder)
        return []

    admitted: list[str] = []

    def admit(_landscape: LandscapeSettings, payloads: PayloadStoreSettings) -> None:
        admitted.append(str(payloads.base_path))

    monkeypatch.setattr(cli, "admit_pipeline_stores", admit)
    monkeypatch.setattr(managed, "admit_pipeline_stores", admit)
    with patch("elspeth.cli.load_secrets_from_config", side_effect=load) as secrets:
        result = CliRunner().invoke(app, ["resume", run_id, "-s", str(settings), "--format", "json"])
    secrets.assert_called_once()
    assert result.exit_code == 1, result.output
    assert set(admitted) == {folder}


@pytest.mark.parametrize("flags", [[], ["--execute"]])
def test_marked_export_refuses_before_store_or_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "landscape.db"
    _make_landscape_db_with_run(path)
    settings = _write_settings(tmp_path, path)
    with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(runs_table).values(payloads_purged_at=datetime.now(UTC)))
    with patch("elspeth.engine.orchestrator.export.resume_audit_export") as driver:
        result = CliRunner().invoke(app, ["export-resume", "run-export", "-s", str(settings), "--format", "json", *flags])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["cause"] == "payloads_purged"
    driver.assert_not_called()
    assert not (tmp_path / ".elspeth" / "payloads").exists()


def test_unbound_follower_never_registers(tmp_path: Path) -> None:
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    (tmp_path / "payloads").rename(tmp_path / "moved")
    with patch("elspeth.engine.Orchestrator.join_run") as join:
        result = CliRunner().invoke(app, ["join", run_id, "-s", str(settings)])
    assert result.exit_code == 1, result.output
    assert "payload" in result.output.lower()
    join.assert_not_called()
    assert not (tmp_path / "payloads").exists()
