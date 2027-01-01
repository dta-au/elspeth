"""Offline CLI enrollment and managed command admission."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from sqlalchemy.engine import make_url
from structlog.testing import capture_logs
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.enroll import enroll
from tests.fixtures.public_purge import _write_settings


def _operator(tmp_path: Path, url: str) -> tuple[ActivationTarget, Path, dict[str, str]]:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "cli", 3)
    settings = _write_settings(tmp_path, make_url(url).get_backend_name(), tmp_path / "payloads")
    return (
        target,
        settings,
        {
            "ELSPETH_ACTIVATION_RECORD": str(target.record_path),
            "ELSPETH_ACTIVATION_DEPLOYMENT": target.deployment_id,
            "ELSPETH_ACTIVATION_GENERATION": str(target.generation),
            "PURGE_TEST_URL": url,
        },
    )


def _run(settings: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("ELSPETH_")}
    return subprocess.run(
        [sys.executable, "-m", "elspeth.enroll", "--settings", str(settings)],
        cwd=settings.parent,
        env=inherited | env,
        capture_output=True,
        text=True,
        check=False,
    )


def assert_enrollment(tmp_path: Path, url: str) -> None:
    target, settings, env = _operator(tmp_path, url)
    result = _run(settings, env)
    assert result.returncode == 0, result.stderr
    with target.launch() as active:
        assert not active.has_web_stores
        active.verify_existing(landscape_url=url)
        from elspeth.core.landscape.database import LandscapeDB
        from elspeth.core.payload_ledger.provisioning import require_ready_payload_root

        with LandscapeDB.from_url(url, create_tables=False, read_only=True) as db:
            active.require_binding(require_ready_payload_root(db, tmp_path / "payloads"))
            with db.read_only_connection() as conn:
                assert conn.exec_driver_sql("SELECT DISTINCT schema_epoch FROM payload_namespaces").scalars().all() == [59]
                assert conn.exec_driver_sql("SELECT count(*) FROM payload_uses").scalar_one() == 0
                assert conn.exec_driver_sql("SELECT env_var_name, outcome FROM secret_resolutions ORDER BY timestamp").all() == [
                    ("PURGE_TEST_URL", "success")
                ]
    preview = CliRunner().invoke(app, ["--managed", "purge", "--settings", str(settings), "--dry-run"], env=env)
    assert preview.exit_code == 2, preview.output
    assert preview.stderr == "Payload cleanup is unavailable in this build, so no files were removed.\n"
    record = target.record_path.read_bytes()
    assert _run(settings, env).returncode == 1
    assert target.record_path.read_bytes() == record


def test_fresh_enrollment_still_refuses_managed_purge(tmp_path: Path) -> None:
    assert_enrollment(tmp_path, f"sqlite:///{tmp_path}/nested/audit.db")


def test_enrollment_ignores_dotenv(tmp_path: Path) -> None:
    target, settings, env = _operator(tmp_path, f"sqlite:///{tmp_path}/audit.db")
    (tmp_path / ".env").write_text("ELSPETH_ACTIVATION_GENERATION=3\n")
    del env["ELSPETH_ACTIVATION_GENERATION"]
    result = _run(settings, env)
    assert result.returncode == 1
    assert "ActivationError" in result.stderr
    assert not target.record_path.exists()


def test_enrollment_leaves_unknown_plugin_handling_to_runtime_use(tmp_path: Path) -> None:
    _target, settings, env = _operator(tmp_path, f"sqlite:///{tmp_path}/audit.db")
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    first_source = next(iter(document["sources"].values()))
    first_source["plugin"] = "not-installed"
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")

    result = _run(settings, env)

    assert result.returncode == 0, result.stderr


def test_enrollment_logs_store_opening_secret_when_landscape_open_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, settings, env = _operator(tmp_path, f"sqlite:///{tmp_path}/audit.db")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def refuse_open(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("controlled open refusal")

    monkeypatch.setattr("elspeth.enroll.LandscapeDB.from_url", refuse_open)
    with capture_logs() as logs, pytest.raises(RuntimeError, match="controlled open refusal"):
        enroll(settings, target)

    assert logs == [
        {
            "event": "secret_access",
            "secret_name": "PURGE_TEST_URL",
            "principal_id": None,
            "occurrence_kind": "enroll",
            "outcome": "success",
            "log_level": "info",
        }
    ]


@pytest.mark.parametrize("case", ["database", "sidecar", "payloads", "shared", "remote", "overlap", "cold", "malformed"])
def test_refuse_before_initialization(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from elspeth.enroll import main

    database = tmp_path / "audit.db"
    url = f"sqlite:///{database}"
    target, settings, env = _operator(tmp_path, url)
    root = tmp_path / "payloads"
    config = yaml.safe_load(settings.read_text())
    if case == "database":
        database.write_bytes(b"original")
    elif case == "sidecar":
        (tmp_path / "audit.db-wal").write_bytes(b"original")
    elif case == "payloads":
        root.mkdir()
        (root / "original").touch()
    elif case == "shared":
        config["payload_store"]["shared"] = True
    elif case == "remote":
        config["payload_store"]["backend"] = "s3"
    elif case == "overlap":
        config["payload_store"]["base_path"] = str(tmp_path / "audit.db-wal")
    elif case == "cold":
        with target.provision(url, root, fresh_only=True):
            pass
    settings.write_text("bad: [sensitive-canary" if case == "malformed" else yaml.safe_dump(config))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["elspeth.enroll", "--settings", str(settings)])
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 1
    assert "sensitive-canary" not in capsys.readouterr().err
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and path.name != ".provision"} == {
        path: data for path, data in before.items() if path.name != ".provision"
    }
