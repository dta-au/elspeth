"""An output whose own options hold a credential takes its rows, and the credential stays in the settings.

The same holds for a column title below a column name that reads like a
credential, such as ``customer_key``. The effect of a write is identified by
the settings that the audit trail records for the output.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.landscape.schema import runs_table, sink_effects_table
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.orchestrator import audit_export_effects
from tests.fixtures.landscape import expire_sink_effect_lease
from tests.helpers.credential_search import files_holding
from tests.integration.cli.test_dataverse_command_line_resume import _ROWS, _assert_finished, _command, _dataverse_settings, _sent
from tests.integration.cli.test_output_that_cannot_be_reached import _recorded
from tests.integration.cli.test_resume_output_content import _ONE_FINALIZED, _cut_run, _start_directory
from tests.unit.cli.test_signed_export_fresh_preflight import _export_settings

runner = CliRunner()
_CREDENTIAL = "only-in-the-settings-Zq7"
_KEY = "test-fingerprint-key"
_TITLES = {"id": "ID", "customer_key": "Customer Key"}


@pytest.fixture(autouse=True)
def _fingerprint_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", _KEY)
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


_BACK = "Put the old one back, and the run can be resumed."
_EITHER = f"ELSPETH_FINGERPRINT_KEY or a credential in these options is not the one that the run started with. {_BACK}"
_REMOVED = "The run started with ELSPETH_FINGERPRINT_KEY, and now it is not set. Set the old key again, and the run can be resumed."
_ADDED = "The run started without ELSPETH_FINGERPRINT_KEY, and now it is set. Remove it again, and the run can be resumed."


def _use(monkeypatch: pytest.MonkeyPatch, settings: Path, key: str | None, secret: str) -> None:
    """Without a key, developer mode lets a run with a credential start."""
    if key is None:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    else:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    config = json.loads(settings.read_text())
    config["sinks"]["out"]["options"]["auth"]["client_secret"] = secret
    settings.write_text(json.dumps(config))


def _refused_without_a_write(root: Path, settings: Path) -> str:
    """The answer of a refused resume; ``_command`` would lapse the leases, which is a write."""

    def stored() -> list[str]:
        with closing(sqlite3.connect(root / "audit.db")) as store:
            return list(store.iterdump())

    before = stored()
    result = runner.invoke(app, ["resume", _recorded(root)[0], "--settings", str(settings), "--execute"])
    assert (result.exit_code, _sent(root)) == (1, ["a", "b"]), result.output
    assert stored() == before
    return " ".join(result.output.split())


@pytest.mark.parametrize(
    ("at_the_start", "at_the_resume", "told"),
    [
        (_KEY, (_KEY, "another-secret-Kp4"), _EITHER),
        (_KEY, ("another-fingerprint-key", _CREDENTIAL), _EITHER),
        (_KEY, (None, _CREDENTIAL), _REMOVED),
        (None, (_KEY, _CREDENTIAL), _ADDED),
    ],
    ids=["other_credential", "other_key", "key_removed", "key_added"],
)
def test_a_resume_needs_the_credential_and_the_key_of_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at_the_start: str | None, at_the_resume: tuple[str | None, str], told: str
) -> None:
    """The refused resume writes nothing, and with the old values the same run finishes."""
    settings = _with_a_client_secret(tmp_path)
    _use(monkeypatch, settings, at_the_start, _CREDENTIAL)
    assert _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")[0] == 4

    _use(monkeypatch, settings, *at_the_resume)
    output = _refused_without_a_write(tmp_path, settings)

    assert f"Changed since the start: sink 'out' (auth.client_secret). {told}" in output
    assert not [value for value in (_CREDENTIAL, "another-secret-Kp4", _KEY, "another-fingerprint-key") if value in output]

    _use(monkeypatch, settings, at_the_start, _CREDENTIAL)
    code, output = _command(monkeypatch, tmp_path, settings, resume=True)

    assert code == 0, output
    assert _sent(tmp_path) == list(_ROWS)
    _assert_finished(tmp_path)


def test_a_resume_without_a_key_outside_developer_mode_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _with_a_client_secret(tmp_path)
    assert _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")[0] == 4

    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    output = _refused_without_a_write(tmp_path, settings)

    assert _REMOVED in output
    assert _CREDENTIAL not in output


@pytest.mark.parametrize("titled", [False, True], ids=["no_credential", "column_title"])
def test_another_fingerprint_key_refuses_only_a_run_that_used_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, titled: bool) -> None:
    """The run made one of its two writes to the file before it was cut."""
    root = tmp_path / "run"
    settings = _start_directory(root, "csv", "write", None, None)
    if titled:
        source = root / "in.csv"
        source.write_text(source.read_text().replace("id,name", "id,customer_key"))
        config = yaml.safe_load(settings.read_text())
        config["sources"]["rows"]["options"]["schema"]["fields"] = ["id: int", "customer_key: str"]
        config["sinks"]["out"]["options"]["headers"] = _TITLES
        settings.write_text(yaml.safe_dump(config))
    command = ["resume", _cut_run(root, settings, _ONE_FINALIZED), "--settings", str(settings), "--execute"]

    with monkeypatch.context() as other:
        other.setenv("ELSPETH_FINGERPRINT_KEY", "another-fingerprint-key")
        result = runner.invoke(app, command)
    if titled:
        assert result.exit_code == 1, result.output
        assert "Changed since the start: sink 'out' (headers.customer_key). " in " ".join(result.output.split())
        result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    rows = csv.DictReader((root / "out.csv").read_text().splitlines())
    assert sorted(row["Customer Key" if titled else "name"] for row in rows) == [f"new{index}" for index in range(6)]


@pytest.mark.parametrize("key", [None, "a-fingerprint-key"], ids=["no_key", "key"])
def test_a_resume_notices_another_length_for_a_column(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    """The length below ``customer_key`` is a number, so the run needs no key."""
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    if key is not None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
    root = tmp_path / "run"
    settings = _start_directory(root, "csv", "write", None, None)
    source = root / "in.csv"
    source.write_text(source.read_text().replace("id,name", "id,customer_key"))
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["options"]["schema"]["fields"] = ["id: int", "customer_key: str"]
    lengths = {"customer_key": 50}
    config["transforms"][0] |= {"plugin": "truncate", "options": {"schema": {"mode": "observed"}, "fields": lengths}}
    settings.write_text(yaml.safe_dump(config))
    command = ["resume", _cut_run(root, settings, _ONE_FINALIZED), "--settings", str(settings), "--execute"]

    lengths["customer_key"] = 2
    settings.write_text(yaml.safe_dump(config))
    refused = runner.invoke(app, command)
    assert refused.exit_code == 1, refused.output
    assert "Changed since the start: transform 'pass' (fields). " in " ".join(refused.output.split())

    lengths["customer_key"] = 50
    settings.write_text(yaml.safe_dump(config))
    done = runner.invoke(app, command)
    assert done.exit_code == 0, done.output


def test_a_resume_with_an_added_step_names_it(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _start_directory(root, "csv", "write", None, None)
    at_the_start = settings.read_text()
    command = ["resume", _cut_run(root, settings, _ONE_FINALIZED), "--settings", str(settings), "--execute"]
    config = yaml.safe_load(at_the_start)
    added = {"name": "added", "plugin": "passthrough", "input": "to_added", "on_success": "out", "on_error": "discard"}
    config["transforms"][0]["on_success"] = "to_added"
    config["transforms"].append(added | {"options": {"schema": {"mode": "observed"}}})
    settings.write_text(yaml.safe_dump(config))

    refused = runner.invoke(app, command)

    assert refused.exit_code == 1, refused.output
    assert "New since the start: transform 'added'. " in " ".join(refused.output.split())
    settings.write_text(at_the_start)
    done = runner.invoke(app, command)
    assert done.exit_code == 0, done.output


def test_the_record_of_a_source_reads_its_credential_through_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each time the run records the source, also before the first row."""
    settings = _column_settings(tmp_path, titled="out")
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["options"]["field_mapping"] = {"customer_key": "customer"}
    del config["sinks"]["out"]["options"]["headers"]
    settings.write_text(yaml.safe_dump(config))
    recorded: dict[str, list[str]] = {}
    record = RunLifecycleRepository.record_run_source

    def seen(self: RunLifecycleRepository, **values: Any) -> Any:
        recorded[key].append(values["config_hash"])
        return record(self, **values)

    monkeypatch.setattr(RunLifecycleRepository, "record_run_source", seen)
    for key in ("one-key", "another-key"):
        recorded[key] = []
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
        assert result.exit_code == 0, result.output

    one, another = recorded.values()
    assert len(one) == len(another) >= 2
    assert len(set(one)) == len(set(another)) == 1
    assert set(one).isdisjoint(another)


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
