"""Cold CLI admission checks are advisory. The engine owns the write-side fence."""

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth import cli, managed
from elspeth.cli import app, bootstrap_and_run
from elspeth.cli_payload import payload_policy
from elspeth.config_loading import load_store_settings
from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.config import LandscapeSettings, PayloadStoreSettings, SecretsConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.provisioning import POPULATED_ROOT_MESSAGE, require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.security.command_accesses import CommandSecretAccesses, command_accesses
from elspeth.engine.bootstrap import resolve_preflight
from tests.fixtures.run_payload_admission import WEB_POLICY, promoted
from tests.integration.cli.test_cli import _make_jsonl_settings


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
        binding = require_ready_payload_root(db, tmp_path / "payloads")
        with db.engine.connect() as conn:
            row = conn.execute(select(runs_table.c.run_id, runs_table.c.payload_namespace)).one()
            assert row.run_id == "fixed-cli-run"
            assert row.payload_namespace == binding.namespace


def _nonlive_settings(tmp_path: Path, mode: RunMode) -> Path:
    settings = _make_jsonl_settings(tmp_path)
    (tmp_path / "data.csv").write_text("id,name\n")
    raw = yaml.safe_load(settings.read_text())
    raw["concurrency"] = {"max_workers": 1}
    settings.write_text(yaml.safe_dump(raw))
    source = bootstrap_and_run(settings)
    raw.update(run_mode=mode.value, replay_from=source.run_id)
    settings.write_text(yaml.safe_dump(raw))
    return settings


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("command", ["run", "validate", "bootstrap"])
@pytest.mark.parametrize("problem", ["wrong-pair", "missing"])
def test_nonlive_refuses_unusable_source_before_loading_secrets(tmp_path: Path, mode: RunMode, command: str, problem: str) -> None:
    settings = _nonlive_settings(tmp_path, mode)
    (tmp_path / "payloads").rename(tmp_path / "moved")
    if problem == "wrong-pair":
        from elspeth.core.payload_ledger.provisioning import provision_payload_root

        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'other.db'}") as other:
            provision_payload_root(other, tmp_path / "payloads")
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
    assert (tmp_path / "payloads").exists() == (problem == "wrong-pair")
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


def _record_mode(path: Path, parent: str, *, replay: bool) -> None:
    with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False) as db:
        context = RunPayloadContext.stage(db, root=path.parent / "payloads", run_id="candidate", source_run_id=parent if replay else None)
        promoted(context, mode=RunMode.REPLAY if replay else RunMode.LIVE)


@pytest.mark.parametrize("flags", [[], ["--execute"]])
def test_replay_resume_refuses_before_loading_secrets(tmp_path: Path, flags: list[str]) -> None:
    settings = _make_jsonl_settings(tmp_path)
    parent = bootstrap_and_run(settings).run_id
    _record_mode(tmp_path / "landscape.db", parent, replay=True)
    with patch("elspeth.cli.load_secrets_from_config", side_effect=AssertionError("secret loader reached")) as secrets:
        result = CliRunner().invoke(app, ["resume", "candidate", "-s", str(settings), "--format", "json", *flags])
    assert result.exit_code == 1, result.output
    assert "mode-aware resume" in result.stderr
    secrets.assert_not_called()


@pytest.mark.parametrize(
    "named_by", ["variable", "capitals", "default", "environment", "embedded", "explicit", "other backend", "other path"]
)
@pytest.mark.parametrize("replay", ["used", "other"])
def test_the_early_check_of_a_resume_reads_the_database_that_the_resume_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_by: str, replay: str
) -> None:
    """Only one copy records the candidate as a replay."""
    settings = _make_jsonl_settings(tmp_path)
    parent = bootstrap_and_run(settings).run_id
    used = tmp_path / "landscape.db"
    other = tmp_path / "other.db"
    with sqlite3.connect(used) as recorded, sqlite3.connect(other) as copy:
        recorded.backup(copy)
    _record_mode(used, parent, replay=replay == "used")
    _record_mode(other, parent, replay=replay == "other")
    run_id = "candidate"
    config = yaml.safe_load(settings.read_text())
    flags = []
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if named_by == "explicit":
        config["landscape"]["url"] = "${DATABASE_URL}"
        flags = ["--database", str(used)]
    elif named_by == "other backend":
        config["landscape"] |= {"backend": "postgresql", "url": "postgresql://database.example/audit"}
        flags = ["--database", str(used)]
    elif named_by == "other path":  # A given path is no text with variables.
        folder = tmp_path / "a${NOT_A_VARIABLE}b"
        folder.mkdir()
        with sqlite3.connect(used) as recorded, sqlite3.connect(folder / used.name) as copy:
            recorded.backup(copy)
        used = folder / used.name
        flags = ["--database", str(used)]
    elif named_by == "embedded":
        config["landscape"]["url"] = f"sqlite:///{tmp_path}/${{DATABASE_URL:-landscape.db}}"
    elif named_by in ("default", "environment"):
        default = used if named_by == "default" else other
        config["landscape"]["url"] = f"${{DATABASE_URL:-sqlite:///{default}}}"
        if named_by == "environment":
            monkeypatch.setenv("DATABASE_URL", f"sqlite:///{used}")
    elif named_by == "variable":
        config["landscape"]["url"] = f"sqlite:///{other}"
        monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", f"sqlite:///{used}")
    else:
        monkeypatch.chdir(tmp_path)  # A file without a section names the database in ./data.
        (tmp_path / "data").mkdir()
        other = other.rename(tmp_path / "data" / "audit.db")
        config["LANDSCAPE"] = config.pop("landscape")
    settings.write_text(yaml.dump(config))
    with patch("elspeth.cli.load_secrets_from_config", return_value=[]) as secrets:
        result = CliRunner().invoke(app, ["--no-dotenv", "resume", run_id, "-s", str(settings), "--format", "json", *flags])
    assert result.exit_code == 1, result.output
    assert secrets.called == (replay == "other")
    assert ("mode-aware resume" in result.stderr) == (replay == "used")


@pytest.mark.parametrize("mapping", ["DATABASE_URL", "ELSPETH_LANDSCAPE__URL"])
def test_explicit_replay_database_is_checked_before_loading_the_mapped_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapping: str
) -> None:
    settings = _make_jsonl_settings(tmp_path)
    parent = bootstrap_and_run(settings).run_id
    target = tmp_path / "landscape.db"
    _record_mode(target, parent, replay=True)
    config = yaml.safe_load(settings.read_text())
    config["landscape"]["url"] = "${DATABASE_URL:-sqlite:///unused.db}"
    config["secrets"] = {"source": "keyvault", "vault_url": "https://example.vault.azure.net", "mapping": {mapping: "audit-url"}}
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.delenv(mapping, raising=False)
    args = ["--no-dotenv", "resume", "candidate", "-s", str(settings), "--database", str(target)]
    with patch.object(cli, "load_secrets_from_config") as secrets:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "mode-aware resume" in result.output
    secrets.assert_not_called()


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("flags", [[], ["--execute"]])
def test_resume_checks_the_replay_store_selected_by_a_mapped_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: bool, flags: list[str]
) -> None:
    settings = _make_jsonl_settings(tmp_path)
    parent = bootstrap_and_run(settings).run_id
    _record_mode(tmp_path / "landscape.db", parent, replay=True)
    config = yaml.safe_load(settings.read_text())
    url = config["landscape"]["url"]
    config["landscape"]["url"] = "${DATABASE_URL:-sqlite:///unused.db}"
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"DATABASE_URL": "audit-url"},
    }
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if present:
        monkeypatch.setenv("DATABASE_URL", "sqlite:///other.db")

    def load(_config: object, *, recorder: CommandSecretAccesses) -> None:
        assert not recorder.waiting_accesses
        admit.assert_not_called()
        monkeypatch.setenv("DATABASE_URL", url)

    with (
        patch.object(cli, "admit_pipeline_stores", wraps=cli.admit_pipeline_stores) as admit,
        patch.object(cli, "load_secrets_from_config", side_effect=load) as secrets,
    ):
        result = CliRunner().invoke(app, ["--no-dotenv", "resume", "candidate", "-s", str(settings), *flags])
    secrets.assert_called_once()
    assert result.exit_code == 1, result.output
    assert "Cannot resume replay run 'candidate'" in result.output


def test_resume_missing_address_and_explicit_database_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_jsonl_settings(tmp_path)
    parent = bootstrap_and_run(settings).run_id
    target = tmp_path / "landscape.db"
    _record_mode(target, parent, replay=False)
    config = yaml.safe_load(settings.read_text())
    config["landscape"]["url"] = "${DATABASE_URL}"
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    args = ["--no-dotenv", "resume", "candidate", "-s", str(settings)]
    missing = tmp_path / "missing.db"
    with patch.object(cli, "load_secrets_from_config") as secrets:
        result = CliRunner().invoke(app, args)
        explicit = CliRunner().invoke(app, [*args, "--database", str(missing)])
    assert result.exit_code == explicit.exit_code == 1
    assert "Required environment variable 'DATABASE_URL' is not set." in result.output
    assert f"Database file not found: {missing}" in explicit.output
    assert not missing.exists()
    secrets.assert_not_called()
    with patch.object(cli, "load_secrets_from_config", return_value=[]) as loaded:
        selected = CliRunner().invoke(app, [*args, "--database", str(target)])
    loaded.assert_called_once()
    assert selected.exit_code == 1, selected.output
    assert "Required environment variable 'DATABASE_URL' is not set." in selected.output


@pytest.mark.parametrize("other", [None, "payload_store", "landscape"])
def test_command_end_replaces_only_the_address_before_checking_mappings(tmp_path: Path, other: str | None) -> None:
    settings = _make_jsonl_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    config["landscape"]["url"] = "${DATABASE_URL}"
    mapping = {"DATABASE_URL": "audit-url"}
    if other == "payload_store":
        config["payload_store"]["base_path"] = "${DATABASE_URL}"
    if other == "landscape":
        mapping["ELSPETH_LANDSCAPE__BACKEND"] = "backend"
    config["secrets"] = {"source": "keyvault", "vault_url": "https://example.vault.azure.net", "mapping": mapping}
    settings.write_text(yaml.safe_dump(config))
    target = tmp_path / "selected.db"
    with (
        command_accesses("resume") as accesses,
        patch.object(cli, "admit_pipeline_stores") as admit,
        patch.object(cli, "_open_command_access_store", return_value=None) as opened,
    ):
        cli._open_command_access_store_from_settings(settings, str(target))
        assert not accesses.waiting_accesses
        if other is None:
            assert admit.call_args.args[0].url == f"sqlite:///{target}"
            opened.assert_called_once_with(f"sqlite:///{target}", None, no_wait=True)
        else:
            admit.assert_not_called()
            opened.assert_not_called()


def test_command_end_reads_a_store_address_that_the_command_has_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_jsonl_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"ELSPETH_LANDSCAPE__URL": "audit-url"},
    }
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", f"sqlite:///{tmp_path / 'loaded.db'}")
    with patch.object(cli, "admit_pipeline_stores"), patch.object(cli, "_open_command_access_store", return_value=None) as opened:
        cli._open_command_access_store_from_settings(settings, None)
    opened.assert_called_once_with(f"sqlite:///{tmp_path / 'loaded.db'}", None, no_wait=True)


@pytest.mark.parametrize("backend", ["sqlcipher", "postgresql"])
def test_a_given_address_keeps_only_an_encrypted_backend(tmp_path: Path, backend: str) -> None:
    settings = _make_jsonl_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    config["landscape"] = {"backend": backend, "url": "postgresql://database.example/audit"}
    settings.write_text(yaml.safe_dump(config))
    stores = load_store_settings(settings, secrets=SecretsConfig(), database_url=f"sqlite:///{tmp_path / 'given.db'}")
    assert stores is not None
    assert stores[0].backend == ("sqlcipher" if backend == "sqlcipher" else "sqlite")


def test_command_end_still_waits_if_one_of_two_secrets_is_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_jsonl_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"ELSPETH_LANDSCAPE__URL": "audit-url", "OTHER_LOADED": "other"},
    }
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.delenv("ELSPETH_LANDSCAPE__URL", raising=False)
    monkeypatch.setenv("OTHER_LOADED", "loaded")
    with patch.object(cli, "admit_pipeline_stores"), patch.object(cli, "_open_command_access_store", return_value=None) as opened:
        cli._open_command_access_store_from_settings(settings, None)
    opened.assert_not_called()


def test_command_end_expands_only_store_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_jsonl_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    url = config["landscape"]["url"]
    config["landscape"]["url"] = f"${{DATABASE_URL:-{url}}}"
    config["payload_store"]["base_path"] = "${PAYLOAD_ROOT}"
    config["sinks"] = {"unused": {"options": {"path": "${ABSENT_SINK_PATH}"}}}
    settings.write_text(yaml.safe_dump(config))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ABSENT_SINK_PATH", raising=False)
    monkeypatch.setenv("PAYLOAD_ROOT", str(tmp_path))
    with (
        command_accesses("resume") as accesses,
        patch.object(cli, "admit_pipeline_stores") as admit,
        patch.object(cli, "_open_command_access_store", return_value=None) as opened,
    ):
        cli._open_command_access_store_from_settings(settings, None)
        opened.assert_called_once_with(url, None, no_wait=True)
        assert admit.call_args.args[1].base_path == tmp_path
        assert [(item.declaration.env_var_name, item.failure_class) for item in accesses.waiting_accesses] == [
            ("DATABASE_URL", "not_found")
        ]


def test_the_early_check_of_a_resume_leaves_a_database_that_a_secret_names_to_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_jsonl_settings(tmp_path)
    run_id = bootstrap_and_run(settings).run_id
    config = yaml.safe_load(settings.read_text())
    url = config["landscape"]["url"]
    with sqlite3.connect(tmp_path / "landscape.db") as recorded, sqlite3.connect(tmp_path / "other.db") as copy:
        recorded.backup(copy)
    _record_mode(tmp_path / "other.db", run_id, replay=True)
    _record_mode(tmp_path / "landscape.db", run_id, replay=False)
    run_id = "candidate"
    config["landscape"]["url"] = f"sqlite:///{tmp_path / 'other.db'}"
    config["secrets"] = {
        "source": "keyvault",
        "vault_url": "https://example.vault.azure.net",
        "mapping": {"ELSPETH_LANDSCAPE__URL": "audit-url"},
    }
    settings.write_text(yaml.dump(config))
    monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", "")
    monkeypatch.delenv("ELSPETH_LANDSCAPE__URL")

    def load(_config: object, *, recorder: object) -> list[object]:
        assert recorder is not None
        monkeypatch.setenv("ELSPETH_LANDSCAPE__URL", url)
        return []

    with patch("elspeth.cli.load_secrets_from_config", side_effect=load) as secrets:
        result = CliRunner().invoke(app, ["resume", run_id, "-s", str(settings), "--format", "json"])
    secrets.assert_called_once()
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 1, result.output
    assert "mode-aware resume" not in result.stderr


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

    def load(_config: object, *, recorder: object) -> list[object]:
        assert recorder is not None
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
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 1, result.output
    assert set(admitted) == {folder}


def test_cli_continuation_restores_attribution_and_storage_policy(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        stage = RunPayloadContext.stage(db, root=tmp_path / "payloads", run_id="web", policy=WEB_POLICY)
        promoted(stage)
        policy = payload_policy(PayloadStoreSettings(shared=True), continuation=(db, "web"))
        assert policy.reopen_policy.shared
        assert (policy.read_user_id, policy.read_auth_provider_type) == ("user-1", "local")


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
