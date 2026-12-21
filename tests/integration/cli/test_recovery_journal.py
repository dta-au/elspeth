"""Journal coverage across single-worker recovery commands."""

import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.journal import LandscapeJournal
from elspeth.core.landscape.schema import runs_table, sidecar_journal_outbox_table, sidecar_journal_receipts_table
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from tests.unit.cli.test_abandon_command import RUN_ID, _abandoned_count, _seed_leaderless_run
from tests.unit.cli.test_abandon_command import _write_settings as abandon_settings
from tests.unit.cli.test_signed_export_fresh_preflight import _export_settings

runner = CliRunner()


def _interrupt_sink(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
    if seam is SinkEffectExecutionSeam.BEFORE_RESERVATION:
        raise SinkEffectInjectedFault(seam)


def _seed(tmp_path: Path, command: str, journal: Path) -> list[str]:
    database = tmp_path / "landscape.db"
    url = f"sqlite:///{database}"
    if command == "abandon":
        settings = abandon_settings(tmp_path, database)
    else:
        settings = _export_settings(
            tmp_path, signed=False, exporter_version="landscape-exporter-auth-v2", compartment_id="test-compartment"
        )
    config = yaml.safe_load(settings.read_text())
    config["landscape"].update(dump_to_jsonl=True, dump_to_jsonl_path=journal.name, dump_to_jsonl_fail_on_error=True)
    if command == "resume":
        del config["landscape"]["export"]
        del config["sinks"]["archive"]
        config["sinks"]["default"]["options"]["format"] = "jsonl"
    settings.write_text(yaml.safe_dump(config))

    if command == "abandon":
        with LandscapeDB.from_url(url, dump_to_jsonl=True, dump_to_jsonl_path=journal.name) as db:
            _seed_leaderless_run(db)
        run_id = RUN_ID
    else:
        fault = (
            patch.object(SinkEffectCoordinator, "_fault", _interrupt_sink)
            if command == "resume"
            else patch("elspeth.engine.orchestrator.run_lifecycle.export_landscape", side_effect=OSError("export unavailable"))
        )
        with fault:
            result = runner.invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
        assert result.exit_code != 0, result.output
        with LandscapeDB.from_url(url, create_tables=False, read_only=True) as db, db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    return ["--no-dotenv", command, run_id, "-s", str(settings)]


@pytest.mark.parametrize("command", ["resume", "export-resume", "abandon"])
@pytest.mark.parametrize("strict_failure", [False, True], ids=["delivery", "strict"])
def test_recovery_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, strict_failure: bool) -> None:
    monkeypatch.chdir(tmp_path)
    journal = tmp_path / "recovery.jsonl"
    owner = sha256(str(journal.resolve()).encode()).hexdigest()
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    args = _seed(tmp_path, command, journal)

    outbox = sidecar_journal_outbox_table.c
    receipts = sidecar_journal_receipts_table.c
    runs = runs_table.c

    def snapshot():
        with LandscapeDB.from_url(url, create_tables=False, read_only=True) as db, db.connection() as conn:
            return (
                conn.execute(select(runs.status, runs.export_status)).one(),
                set(conn.execute(select(outbox.journal_owner, outbox.batch_id))),
                set(conn.execute(select(receipts.journal_owner, receipts.batch_id))),
                journal.read_bytes(),
            )

    with patch.object(LandscapeJournal, "_append_payload_locked", side_effect=OSError("offline")):
        # Queue a real committed batch without changing recovery eligibility.
        with (
            LandscapeDB.from_url(url, create_tables=False, dump_to_jsonl=True, dump_to_jsonl_path=journal.name) as db,
            db.write_connection() as conn,
        ):
            conn.execute(runs_table.update().values(status=runs.status))
        before = snapshot()
        _, backlog, acknowledged, prefix = before
        assert {key for key, _ in backlog} == {owner}
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, (preview.output, preview.exception)
    assert snapshot() == before
    if strict_failure:
        with patch.object(LandscapeJournal, "_append_payload_locked", side_effect=OSError("offline")):
            refused = runner.invoke(app, [*args, "--execute"])
            assert refused.exit_code == 1 and "Error connecting to database" in refused.output, (refused.output, refused.exception)
            assert snapshot() == before

    result = runner.invoke(app, [*args, "--execute", "--format", "json"])
    assert result.exit_code == 0, (result.output, result.exception)
    # Resume prints JSON progress events before the final result document.
    decoder = json.JSONDecoder()
    stream = result.stdout.strip()
    documents = []
    while stream:
        document, offset = decoder.raw_decode(stream)
        documents.append(document)
        stream = stream[offset:].lstrip()
    assert all("event" in event for event in documents[:-1])
    assert documents[-1]["run_id"] == args[2]
    status, pending, delivered, content = snapshot()
    if command == "abandon":
        assert status.status == "interrupted" and _abandoned_count(tmp_path / "landscape.db") == 3
    elif command == "export-resume":
        assert status.export_status == "completed" and (tmp_path / "audit-export.json").is_file()
    else:
        assert status.status == "completed" and (tmp_path / "output.json").is_file()
    assert backlog <= delivered
    assert backlog | acknowledged < delivered | pending
    assert content.startswith(prefix)
    records = [json.loads(line) for line in content[len(prefix) :].splitlines()]
    assert {(owner, row["journal_batch_id"]) for row in records} == delivered - acknowledged
    table = "token_outcomes" if command == "abandon" else "sink_effects"
    assert any(row["statement"].startswith(f"INSERT INTO {table} ") and (owner, row["journal_batch_id"]) not in backlog for row in records)


@pytest.mark.parametrize("mode", ["explicit", "same-stem", "independent", "alias", "disabled", "derived"])
def test_recovery_database_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.chdir(tmp_path)
    selected = tmp_path / "selected.db"
    configured = {
        "same-stem": tmp_path / "selected.sqlite",
        "independent": tmp_path / "original" / "audit.db",
        "alias": Path("selected.db"),
    }.get(mode, tmp_path / "original.db")
    with LandscapeDB.from_url(f"sqlite:///{selected}") as db:
        _seed_leaderless_run(db)
    settings = abandon_settings(tmp_path, configured)
    config = yaml.safe_load(settings.read_text())
    config["landscape"].update(dump_to_jsonl=mode != "disabled")
    if mode not in ("same-stem", "derived"):
        config["landscape"]["dump_to_jsonl_path"] = "explicit.jsonl"
    settings.write_text(yaml.safe_dump(config))
    args = ["--no-dotenv", "abandon", RUN_ID, "-s", str(settings), "--database", str(selected)]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, (preview.output, preview.exception)
    assert not list(tmp_path.rglob("*.jsonl"))
    result = runner.invoke(app, [*args, "--execute"])
    if mode in ("explicit", "same-stem"):
        assert result.exit_code == 1 and "journal" in result.output, (result.output, result.exception)
        assert _abandoned_count(selected) == 0
        assert not list(tmp_path.rglob("*.jsonl"))
    else:
        assert result.exit_code == 0, (result.output, result.exception)
        assert _abandoned_count(selected) == 3
        if mode == "disabled":
            assert not list(tmp_path.rglob("*.jsonl"))
        else:
            destination = selected.with_suffix(".journal.jsonl") if mode == "derived" else tmp_path / "explicit.jsonl"
            assert b"token_outcomes" in destination.read_bytes()
    if mode != "alias":
        assert not configured.exists()


def test_override_refuses_hardlinked_journals(tmp_path: Path) -> None:
    original = tmp_path / "original"
    original.mkdir()
    journal = tmp_path / "backup.jsonl"
    journal.touch()
    (original / journal.name).hardlink_to(journal)
    with pytest.raises(ValueError, match="share a journal"):
        LandscapeDB.validate_journal_override(
            f"sqlite:///{original / 'audit.db'}", f"sqlite:///{tmp_path / 'audit.db'}", explicit_path=journal.name
        )
