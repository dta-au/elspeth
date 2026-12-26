"""An output whose own options hold a credential takes its rows, and the credential stays in the settings.

The same holds for a column title below a column name that reads like a
credential, such as ``customer_key``. The effect of a write is identified by
the settings that the audit trail records for the output.
"""

from __future__ import annotations

import csv
import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, sink_effects_table
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.orchestrator import audit_export_effects
from tests.fixtures.landscape import expire_sink_effect_lease
from tests.helpers.credential_search import files_holding
from tests.integration.cli.test_dataverse_command_line_resume import _ROWS, _assert_finished, _command, _dataverse_settings, _sent
from tests.integration.cli.test_resume_output_content import _ONE_FINALIZED, _cut_run, _start_directory
from tests.unit.cli.test_signed_export_fresh_preflight import _export_settings

runner = CliRunner()
_CREDENTIAL = "only-in-the-settings-Zq7"
_TITLES = {"id": "ID", "customer_key": "Customer Key"}


@pytest.fixture(autouse=True)
def _fingerprint_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)


def _with_a_client_secret(root: Path) -> Path:
    settings = _dataverse_settings(root)
    config = json.loads(settings.read_text())
    config["sinks"]["out"]["options"]["auth"] = {
        "method": "service_principal",
        "tenant_id": "tenant-of-the-output",
        "client_id": "client",
        "client_secret": _CREDENTIAL,
    }
    settings.write_text(json.dumps(config))
    return settings


def test_a_resume_finds_the_write_of_an_output_with_a_client_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _with_a_client_secret(tmp_path)

    cut = _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")
    assert (cut[0], _sent(tmp_path)) == (4, ["a", "b"]), cut[1]
    done = _command(monkeypatch, tmp_path, settings, resume=True)

    assert done[0] == 0, done[1]
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)
    assert files_holding(tmp_path, _CREDENTIAL) == {"settings.yaml"}
    assert files_holding(tmp_path, "tenant-of-the-output") == {"settings.yaml", "audit.db"}
    assert _CREDENTIAL not in cut[1] + done[1] + caplog.text


def test_developer_mode_without_a_fingerprint_key_takes_the_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")

    code, output = _command(monkeypatch, tmp_path, _with_a_client_secret(tmp_path), resume=False)

    assert code == 0, output
    _assert_finished(tmp_path)


def test_without_a_fingerprint_key_the_run_does_not_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

    result = runner.invoke(app, ["run", "--settings", str(_with_a_client_secret(tmp_path)), "--execute"])

    assert result.exit_code != 0
    assert "ELSPETH_FINGERPRINT_KEY" in result.output
    assert _CREDENTIAL not in result.output
    assert files_holding(tmp_path, _CREDENTIAL) == {"settings.yaml"}


def _column_settings(root: Path, *, titled: str) -> Path:
    """``out`` cannot encode the second row, which goes to ``aux``; one of the two has column titles."""
    (root / "in.csv").write_text("id,customer_key\n1,plain\n2,caf\u00e9\n", encoding="utf-8")
    observed = {"mode": "observed"}
    options: dict[str, dict[str, Any]] = {
        "out": {"path": str(root / "out.csv"), "encoding": "ascii", "schema": observed},
        "aux": {"path": str(root / "aux.csv"), "schema": observed},
    }
    options[titled]["headers"] = _TITLES
    settings = root / "settings.yaml"
    settings.write_text(
        yaml.safe_dump(
            {
                "sources": {
                    "rows": {
                        "plugin": "csv",
                        "on_success": "out",
                        "options": {"path": str(root / "in.csv"), "schema": observed, "on_validation_failure": "discard"},
                    }
                },
                "sinks": {
                    "out": {"plugin": "csv", "on_write_failure": "aux", "options": options["out"]},
                    "aux": {"plugin": "csv", "on_write_failure": "discard", "options": options["aux"]},
                },
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        )
    )
    return settings


@pytest.mark.parametrize("titled", ["out", "aux"])
def test_a_column_title_never_stops_an_output_or_its_fallback(tmp_path: Path, titled: str) -> None:
    result = runner.invoke(app, ["run", "--settings", str(_column_settings(tmp_path, titled=titled)), "--execute"])

    assert result.exit_code == 0, result.output
    for name, value in (("out", "plain"), ("aux", "caf\u00e9")):
        (row,) = csv.DictReader((tmp_path / f"{name}.csv").read_text(encoding="utf-8").splitlines())
        assert row["Customer Key" if name == titled else "customer_key"] == value


def test_a_new_fingerprint_key_never_makes_a_resume_forget_the_rows_it_wrote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run made one of its two writes to the file before it was cut."""
    root = tmp_path / "run"
    settings = _start_directory(root, "csv", "write", None, None)
    source = root / "in.csv"
    source.write_text(source.read_text().replace("id,name", "id,customer_key"))
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["options"]["schema"]["fields"] = ["id: int", "customer_key: str"]
    config["sinks"]["out"]["options"]["headers"] = _TITLES
    settings.write_text(yaml.safe_dump(config))
    run_id = _cut_run(root, settings, _ONE_FINALIZED)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "another-fingerprint-key")

    result = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    rows = csv.DictReader((root / "out.csv").read_text().splitlines())
    assert sorted(row["Customer Key"] for row in rows) == [f"new{index}" for index in range(6)]


def test_a_column_title_never_stops_an_audit_export_or_its_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _export_settings(tmp_path, signed=False, exporter_version="landscape-exporter-auth-v2", compartment_id="test")
    config = yaml.safe_load(settings.read_text())
    config["sinks"]["archive"]["options"]["headers"] = _TITLES
    settings.write_text(yaml.safe_dump(config))

    class _Cut(SinkEffectCoordinator):
        def _fault(self, seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                raise SinkEffectInjectedFault(seam)

    with monkeypatch.context() as cut:
        cut.setattr(audit_export_effects, "SinkEffectCoordinator", _Cut)
        first = runner.invoke(app, ["--no-dotenv", "run", "--settings", str(settings), "--execute"])
    assert first.exit_code != 0
    with closing(LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False)) as db:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            effects = select(sink_effects_table.c.effect_id).where(sink_effects_table.c.input_kind == "audit_export_snapshot")
            (reserved,) = conn.execute(effects).scalars()
        expire_sink_effect_lease(db.engine, reserved)

        second = runner.invoke(app, ["--no-dotenv", "export-resume", run_id, "--settings", str(settings), "--execute"])

        assert second.exit_code == 0, second.output
        with db.connection() as conn:
            assert conn.execute(effects).scalars().all() == [reserved]
    assert (tmp_path / "audit-export.json").is_file()
