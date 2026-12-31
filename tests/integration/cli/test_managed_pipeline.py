"""A managed CLI invocation owns its deployment lease through database shutdown."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, BackupSet
from elspeth.enroll import enroll
from tests.fixtures.public_purge import _write_settings


@pytest.fixture
def deployment(tmp_path: Path) -> tuple[ActivationTarget, Path, dict[str, str]]:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "primary", 3)
    settings_path = _write_settings(tmp_path, "sqlite", tmp_path / "payloads")
    config = yaml.safe_load(settings_path.read_text())
    config["landscape"]["url"] = f"sqlite:///{tmp_path / 'landscape.db'}"
    settings_path.write_text(yaml.safe_dump(config))
    enroll(settings_path, target)
    return (
        target,
        settings_path,
        {
            "ELSPETH_ACTIVATION_RECORD": str(target.record_path),
            "ELSPETH_ACTIVATION_DEPLOYMENT": target.deployment_id,
            "ELSPETH_ACTIVATION_GENERATION": str(target.generation),
        },
    )


def _persisted_row(database: Path) -> tuple[str, str]:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        ((run_id, row_id),) = conn.execute("SELECT run_id, row_id FROM rows")
    return run_id, row_id


def test_run_and_inspect_share_the_enrolled_target_until_close(deployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, settings, env = deployment
    runner = CliRunner()
    args = ["--managed", "run", "--settings", str(settings), "--execute"]
    backup = BackupSet(backup_id="offline", landscape="1" * 64, payloads="2" * 64)
    close = LandscapeDB.close
    observed = []

    def close_under_lease(db: LandscapeDB) -> None:
        close(db)
        with pytest.raises(ActivationError), target.restore(backup):
            pytest.fail("replacement admitted before the command returned")
        observed.append(db.connection_string)

    monkeypatch.setattr(LandscapeDB, "close", close_under_lease)
    result = runner.invoke(app, args, env=env)
    assert result.exit_code == 0, (result.output, result.exception)
    output = tmp_path / "output.jsonl"
    assert json.loads(output.read_text()) == {"id": "1", "name": "alice"}
    assert observed and set(observed) == {f"sqlite:///{tmp_path / 'landscape.db'}"}
    observed.clear()

    run_id, row_id = _persisted_row(tmp_path / "landscape.db")
    inspect = [
        "--managed",
        "explain",
        "--database",
        str(tmp_path / "landscape.db"),
        "--settings",
        str(settings),
        "--run",
        "latest",
        "--row",
        row_id,
        "--json",
    ]
    details = runner.invoke(app, inspect, env=env)
    assert details.exit_code == 0, (details.output, details.exception)
    source = json.loads(details.stdout)["source_row"]
    assert (source["run_id"], source["row_id"]) == (run_id, row_id)
    assert source["payload_available"] is True
    assert source["source_data"] == {"id": "1", "name": "alice"}
    assert observed and set(observed) == {f"sqlite:///{tmp_path / 'landscape.db'}"}, (details.output, details.exception)
    from tests.fixtures.public_purge import assert_refused, tree_listing

    observed.clear()
    before = tree_listing(tmp_path)
    for verb in ("purge", "reconcile-payloads"):
        assert_refused(["--managed", verb, "--settings", str(settings), "--yes"], env)
        assert tree_listing(tmp_path) == before and not observed
    monkeypatch.setattr(LandscapeDB, "close", close)
    with target.restore(backup):
        pass
    output.unlink()
    blocked = runner.invoke(app, args, env=env)
    assert blocked.exit_code == 1 and "activation" in blocked.output.lower(), blocked.output
    assert not output.exists()


@pytest.mark.parametrize("change", ["stale", "root", "landscape", "shared", "bare", "env-root", "env-landscape"])
def test_managed_run_refuses_before_creating_output(deployment, tmp_path: Path, change: str) -> None:
    target, settings, env = deployment
    config = yaml.safe_load(settings.read_text())
    missing = tmp_path / "wrong"
    if change == "root":
        config["payload_store"]["base_path"] = str(missing)
    if change == "landscape":
        config["landscape"]["url"] = f"sqlite:///{missing}"
    if change == "env-root":
        env["ELSPETH_PAYLOAD_STORE__BASE_PATH"] = str(missing)
    if change == "env-landscape":
        env["ELSPETH_LANDSCAPE__URL"] = f"sqlite:///{missing}"
    if change == "shared":
        config["payload_store"]["shared"] = True
    if change == "stale":
        env["ELSPETH_ACTIVATION_GENERATION"] = str(target.generation - 1)
    settings.write_text(yaml.safe_dump(config))
    managed = [] if change == "bare" else ["--managed"]
    result = CliRunner().invoke(app, [*managed, "run", "--settings", str(settings), "--execute"], env=env)
    assert result.exit_code == 1 and "deployment" in result.output.lower(), result.output
    assert not missing.exists() and not (tmp_path / "output.jsonl").exists()


def test_managed_run_fails_only_the_row_with_an_unregistered_blob_ref(deployment, tmp_path: Path) -> None:
    _, settings, env = deployment
    digest = "abcdef01" * 8
    sentinel = "PRIVATE_SOURCE_VALUE"
    (tmp_path / "data.csv").write_text(f"name,blob_ref\n{sentinel},{digest}\n", encoding="utf-8")
    config = yaml.safe_load(settings.read_text())
    config["sources"]["primary"]["on_success"] = "rows"
    config["transforms"] = [
        {
            "name": "expand",
            "plugin": "blob_text_expand",
            "input": "rows",
            "on_success": "default",
            "on_error": "discard",
            "options": {"blob_ref_field": "blob_ref", "schema": {"mode": "observed"}},
        }
    ]
    settings.write_text(yaml.safe_dump(config))

    result = CliRunner().invoke(app, ["--managed", "run", "--settings", str(settings), "--execute"], env=env)
    # The run finishes. Its only row failed in the step that reads the reference.
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert "Run PARTIAL: 1 rows processed" in result.output
    assert "no registered payload" not in result.output
    assert digest not in result.output
    assert sentinel not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("command", ["resume", "replay"])
def test_managed_source_lookup_checks_raw_settings_before_opening_landscape(deployment, tmp_path: Path, command: str) -> None:
    _, settings, env = deployment
    config = yaml.safe_load(settings.read_text())
    other = tmp_path / "other.db"
    other.write_bytes(b"unrelated")
    config["landscape"]["url"] = f"sqlite:///{other}"
    if command == "replay":
        config.update(run_mode="replay", replay_from="missing", concurrency={"max_workers": 1})
        args = ["run", "--execute"]
    else:
        args = ["resume", "missing"]
    settings.write_text(yaml.safe_dump(config))
    with patch.object(LandscapeDB, "from_url", wraps=LandscapeDB.from_url) as open_database:
        result = CliRunner().invoke(app, ["--managed", *args, "--settings", str(settings)], env=env)
    open_database.assert_not_called()
    assert result.exit_code == 1 and "Wrong Landscape" in result.output, (result.output, result.exception)
    assert other.read_bytes() == b"unrelated"


def test_managed_replay_reads_the_enrolled_source_run(deployment, tmp_path: Path) -> None:
    _, settings, env = deployment
    args = ["--managed", "run", "--settings", str(settings), "--execute"]
    runner = CliRunner()
    live = runner.invoke(app, args, env=env)
    assert live.exit_code == 0, (live.output, live.exception)
    database = tmp_path / "landscape.db"
    run_id, _ = _persisted_row(database)
    config = yaml.safe_load(settings.read_text())
    config.update(run_mode="replay", replay_from=run_id, concurrency={"max_workers": 1})
    settings.write_text(yaml.safe_dump(config))
    output = tmp_path / "output.jsonl"
    output.unlink()
    replay = runner.invoke(app, args, env=env)
    assert replay.exit_code == 0, (replay.output, replay.exception)
    assert not output.exists()  # Replay verifies the virtual sink without writing to the live destination.
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT replay_from_run_id, status FROM runs WHERE run_mode = 'replay'").fetchall() == [(run_id, "completed")]


@pytest.mark.parametrize("command", ["resume", "export-resume", "abandon", "join"])
def test_recovery_commands_check_the_selected_database_before_reading(deployment, tmp_path: Path, command: str) -> None:
    _, settings, env = deployment
    other = tmp_path / "other.db"
    other.write_bytes(b"unrelated")
    result = CliRunner().invoke(app, ["--managed", command, "missing", "--settings", str(settings), "--database", str(other)], env=env)
    assert result.exit_code == 1 and "Wrong Landscape" in result.output, result.output
    assert other.read_bytes() == b"unrelated"
