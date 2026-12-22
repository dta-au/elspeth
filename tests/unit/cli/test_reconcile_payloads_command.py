"""The managed command that reports and removes payload files no ledger record accounts for."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import ReproducibilityGrade
from elspeth.core.landscape import LandscapeDB
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment
from tests.unit.cli.test_purge_command import _database_rows, tree_listing
from tests.unit.core.payload_ledger.test_leftovers import _aged

runner = CliRunner()
_LEFT = b"written by a run that stopped before recording it"
_KEPT = b"recorded by a finished run"


def _command(case: PublicPurgeDeployment, *args: str) -> list[str]:
    return ["--managed", "reconcile-payloads", "--settings", str(case.settings), *args]


def _rows(case: PublicPurgeDeployment) -> dict[str, list[tuple[object, ...]]]:
    with (
        case.target.launch(inspect_only=True),
        LandscapeDB.from_url(case.landscape_url, create_tables=False, read_only=True) as db,
    ):
        return _database_rows(db)


def assert_managed_reconcile(tmp_path: Path, landscape_url: str) -> None:
    """Refusals, the report and a cancelled prompt face the same files the confirmed command removes."""
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(landscape_url, tmp_path))
        case.published_run("finished", _KEPT, grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=1)
        kept, left = hashlib.sha256(_KEPT).hexdigest(), hashlib.sha256(_LEFT).hexdigest()
        root = case.binding.root
        leftover = root / left[:2] / left
        leftover.parent.mkdir(mode=0o700, exist_ok=True)
        leftover.write_bytes(_LEFT)
        temp_id = uuid4().hex
        temp = leftover.with_name(f".{left}.{temp_id}.tmp")
        temp.write_bytes(_LEFT[:9])
        note = root / "notes.txt"
        note.write_text("operator note")
        shared = tmp_path / "shared.yaml"
        config = yaml.safe_load(case.settings.read_text())
        config["payload_store"]["shared"] = True
        shared.write_text(yaml.safe_dump(config))
        sqlite = case.db.engine.dialect.name == "sqlite"
        if sqlite:
            clients.close()
        rows, tree = _rows(case), tree_listing(tmp_path)

        def unchanged() -> None:
            assert tree_listing(tmp_path) == tree
            assert _rows(case) == rows

        with _aged(30):
            for args, managed in [
                (("--delete", "--yes"), False),
                (("--yes",), True),
                (("--delete", "--yes", "--min-age-hours", "0"), True),
                (("--delete", "--yes", "--payload-dir", str(root)), True),
            ]:
                command = _command(case, *args)
                if not managed:
                    command[0] = "--no-dotenv"
                result = runner.invoke(app, command, env=case.env)
                assert result.exit_code in {1, 2} and isinstance(result.exception, SystemExit), (command, result.output)
                unchanged()
            stale = {**case.env, "ELSPETH_ACTIVATION_GENERATION": str(case.target.generation - 1)}
            for command, env in [
                (["--managed", "reconcile-payloads", "--settings", str(shared), "--delete", "--yes"], case.env),
                (_command(case, "--delete", "--yes"), stale),
                (_command(case), stale),
            ]:
                result = runner.invoke(app, command, env=env)
                assert result.exit_code in {1, 2} and isinstance(result.exception, SystemExit), (command, result.output)
                unchanged()

        # Seconds old: reported as too recent, and a confirmed removal leaves it.
        for args in ((), ("--delete", "--yes")):
            result = runner.invoke(app, _command(case, *args), env=case.env)
            assert result.exit_code == 0, (result.output, result.exception)
            assert f"Too recent, left {left}" in result.output and f"Too recent, left temporary file {left} {temp_id}" in result.output
            assert "Leftover files 0, too recent 1." in result.output
            assert leftover.read_bytes() == _LEFT and temp.exists()
        rows, tree = _rows(case), tree_listing(tmp_path)

        with _aged(30):
            report = runner.invoke(app, _command(case), env=case.env)
            assert report.exit_code == 0, (report.output, report.exception)
            assert f"Leftover file {left}" in report.output and f"Leftover temporary file {left} {temp_id}" in report.output
            assert "Not recognised, left 'notes.txt'" in report.output
            assert "Entries listed 4, with a ledger record 1" in report.output
            assert "Left because a run that is still live started before them: files 0, temporary files 0." in report.output
            assert "Report only. No changes made." in report.output
            assert kept not in report.output
            for content in (_LEFT, _KEPT, b"operator note"):
                assert content.decode() not in report.output
            unchanged()

            cancelled = runner.invoke(app, _command(case, "--delete"), env=case.env, input="n\n")
            assert cancelled.exit_code == 1 and "Aborted" in cancelled.output, (cancelled.output, cancelled.exception)
            unchanged()

            removed = runner.invoke(app, _command(case, "--delete", "--yes"), env=case.env)
            assert removed.exit_code == 0, (removed.output, removed.exception)
            assert f"Removed file {left}" in removed.output and f"Removed temporary file {left} {temp_id}" in removed.output
            assert f"Removed files 1, bytes {len(_LEFT)}, already absent 0. Removed temporary files 1" in removed.output
            assert not leftover.exists() and not temp.exists()
            assert note.read_text() == "operator note"

            again = runner.invoke(app, _command(case, "--delete", "--yes"), env=case.env)
            assert again.exit_code == 0, (again.output, again.exception)
            assert "Leftover files 0, too recent 0. Leftover temporary files 0" in again.output
            assert "Removed files 0" in again.output

        if sqlite:
            clients.enter_context(case.target.launch())
            db = clients.enter_context(LandscapeDB.from_url(landscape_url, create_tables=False))
            case = replace(case, db=db)
        assert case.store.retrieve(kept) == _KEPT
        assert case.header("finished").payloads_purged_at is None


def test_managed_reconcile_sqlite(tmp_path: Path) -> None:
    assert_managed_reconcile(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_reconcile_help_states_the_default_and_the_options() -> None:
    result = runner.invoke(app, ["--managed", "reconcile-payloads", "--help"])

    assert result.exit_code == 0, result.output
    for option in ("--settings", "--min-age-hours", "--delete", "--yes"):
        assert option in result.output
    for retired_option in ("--payload-dir", "--database"):
        assert retired_option not in result.output
    text = " ".join(result.output.replace("│", " ").split())
    assert "Remove the reported files. Without it nothing changes." in text
    assert "Requires --managed before reconcile-payloads." in text
