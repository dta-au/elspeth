"""The managed command that reports and removes payload files no ledger record accounts for."""

from __future__ import annotations

import hashlib
import re
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import ReproducibilityGrade
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.closure import PayloadClosureError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.issuance import PayloadIssuanceError
from elspeth.core.retention import leftovers as retention_leftovers
from elspeth.core.retention import purge as retention_purge
from elspeth.core.retention.leftovers import LeftoverManager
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
        # The run ends now, so the files below fall in the time in which the database knows it was executing.
        case.published_run("finished", _KEPT, grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=None)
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
            # The question comes after the count and says what the answer removes, and where.
            asked = " ".join(cancelled.output.split())
            assert f"payload folder {root}: 2 files in no ledger record can be removed, {len(_LEFT) + 9} bytes, changed between 20" in asked
            assert (
                "0 further files that no recorded run explains are left. Continue only if this is the newest copy of this database" in asked
            )
            assert f"Database {_database_name(landscape_url)}, payload folder" in asked
            assert asked.index("can be removed") < asked.index("Remove these files, each older than 24 hours")
            assert "Removed file" not in cancelled.output
            unchanged()

            removed = runner.invoke(app, _command(case, "--delete", "--yes"), env=case.env)
            assert removed.exit_code == 0, (removed.output, removed.exception)
            assert "2 files in no ledger record can be removed" in " ".join(removed.output.split()), "--yes still states it"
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


def _plain(output: str) -> str:
    """The text of a boxed error, without its frame and line breaks."""
    return " ".join("".join(" " if char in "│╭╮╰╯─" else char for char in output).split())


def _database_name(url: str) -> str:
    parsed = make_url(url)
    return "/".join(part for part in (parsed.host, parsed.database) if part)


def test_file_from_a_time_with_no_run_on_record_is_reported_and_never_removed(tmp_path: Path) -> None:
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path))
        left = hashlib.sha256(_LEFT).hexdigest()
        leftover = case.binding.root / left[:2] / left
        leftover.parent.mkdir(mode=0o700)
        leftover.write_bytes(_LEFT)
        clients.close()
        sentence = (
            "1 files were written when no run recorded in this database was active, so this command never removes them. "
            "Check that the database and the payload folder come from the same backup moment."
        )
        with _aged(30):
            report = runner.invoke(app, _command(case), env=case.env)
            refusal = runner.invoke(app, _command(case, "--delete", "--yes"), env=case.env)
            removal = runner.invoke(app, _command(case, "--delete", "--yes", "--database-is-current"), env=case.env)
        for result in (report, refusal, removal):
            assert result.exit_code == (1 if result is refusal else 0), (result.output, result.exception)
            text = " ".join(result.output.split())
            # A refused removal ends after the count, which prints totals and no line per file.
            assert (f"No run on record at its time, left {left}" in text) is (result is not refusal) and sentence in text
            assert "1 unrecorded files are newer than every run recorded in this database; the newest changed at 20" in text
            assert "by hand" not in text
        # With no run on record, every unrecorded file is newer than all of them: --yes alone removes nothing.
        refused = " ".join(refusal.output.split())
        assert "Nothing was removed, because 1 unrecorded files are newer than every run recorded in this database." in refused
        assert "If this is the newest copy, repeat with --database-is-current." in refused
        assert "can be removed" not in refused and "Report only" not in refused
        assert "0 files in no ledger record can be removed. 1 further files that no recorded run explains are left." in " ".join(
            removal.output.split()
        )
        assert leftover.read_bytes() == _LEFT


def test_file_newer_than_every_run_on_record_stops_a_removal_until_the_database_is_stated_current(tmp_path: Path) -> None:
    """Two runs and several files: leftovers of the runs, and files later than both runs, as an older database sees a folder."""
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path))
        for name in ("first", "second"):
            case.published_run(
                name, f"recorded by {name}".encode(), grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=None
            )
        root = case.binding.root

        def unrecorded(label: str, count: int) -> list[Path]:
            paths = []
            for index in range(count):
                content = f"{label} {index}".encode()
                key = hashlib.sha256(content).hexdigest()
                path = root / key[:2] / key
                path.parent.mkdir(mode=0o700, exist_ok=True)
                path.write_bytes(content)
                paths.append(path)
            return paths

        left, newer = unrecorded("left by a run that stopped", 3), unrecorded("recorded by a newer copy of the database", 2)
        clients.close()
        late = {path.lstat().st_ino for path in newer}
        anchor = effects.file_age_anchor
        left_line = "2 further files that no recorded run explains are left. 2 unrecorded files are newer than every run recorded in this database; the newest changed at 20"
        question = "Continue only if this is the newest copy of this database: files that a newer copy has recorded would be lost."
        with patch.object(effects, "file_age_anchor", lambda info: anchor(info) + (3600 if info.st_ino in late else 0)), _aged(30):
            report = runner.invoke(app, _command(case), env=case.env)
            assert report.exit_code == 0, (report.output, report.exception)
            assert "2 unrecorded files are newer than every run recorded in this database" in " ".join(report.output.split())
            misuse = runner.invoke(app, _command(case, "--database-is-current"), env=case.env)
            assert misuse.exit_code == 2, misuse.output
            for args in (("--delete", "--yes"), ("--delete",)):
                refusal = runner.invoke(app, _command(case, *args), env=case.env, input="y\n")
                text = " ".join(refusal.output.split())
                assert refusal.exit_code == 1 and isinstance(refusal.exception, SystemExit), (refusal.output, refusal.exception)
                assert "Nothing was removed, because 2 unrecorded files are newer than every run recorded in this database." in text
                assert "repeat with --database-is-current" in text and "Removed file" not in text and "can be removed" not in text
                assert all(path.exists() for path in left + newer)
            declined = runner.invoke(app, _command(case, "--delete", "--database-is-current"), env=case.env, input="n\n")
            text = " ".join(declined.output.split())
            assert declined.exit_code == 1 and "Aborted" in declined.output, (declined.output, declined.exception)
            assert "3 files in no ledger record can be removed" in text and question in text
            # With the option given, the count and newest time of the later files stand before the question.
            assert text.index(left_line) < text.index(question)
            assert text.index(question) < text.index("Remove these files") and all(path.exists() for path in left + newer)
            removal = runner.invoke(app, _command(case, "--delete", "--yes", "--database-is-current"), env=case.env)
            assert removal.exit_code == 0, (removal.output, removal.exception)
            assert question in " ".join(removal.output.split()), "--yes still states it"
        assert not any(path.exists() for path in left) and all(path.exists() for path in newer)


def test_folder_and_concurrency_errors_say_what_to_do(tmp_path: Path) -> None:
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path))
        left = hashlib.sha256(_LEFT).hexdigest()
        leftover = case.binding.root / left[:2] / left
        leftover.parent.mkdir(mode=0o700)
        leftover.write_bytes(_LEFT)
        clients.close()
        leftover.parent.chmod(0o770)
        for args in ((), ("--delete", "--yes")):
            result = runner.invoke(app, _command(case, *args), env=case.env)
            text = _plain(result.output)
            assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
            assert f"a group or others can write to: {left[:2]}. Make each one private" in text
        leftover.parent.chmod(0o700)
        for error in (PayloadClosureError("stale"), PayloadIssuanceError("stale"), PayloadCommitUnknown("unknown")):
            with patch.object(LeftoverManager, "remove_leftovers", side_effect=error):
                result = runner.invoke(app, _command(case, "--delete", "--yes"), env=case.env)
            text = _plain(result.output)
            assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
            assert "another reconcile-payloads runs on the same store at the same time" in text and "Run the command again." in text
        assert leftover.read_bytes() == _LEFT


def test_managed_reconcile_sqlite(tmp_path: Path) -> None:
    assert_managed_reconcile(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_reconcile_help_states_the_default_and_the_options() -> None:
    result = runner.invoke(app, ["--managed", "reconcile-payloads", "--help"])

    assert result.exit_code == 0, result.output
    for option in ("--settings", "--min-age-hours", "--delete", "--yes", "--database-is-current"):
        assert option in result.output
    assert "--payload-dir" not in result.output and re.search(r"--database(?!-is-current)", result.output) is None
    text = " ".join(result.output.replace("│", " ").split())
    assert "State that this is the newest copy of the database" in text and "--yes does not imply it." in text
    assert "Remove the reported files. Without it nothing changes." in text
    assert "Requires --managed before reconcile-payloads." in text


def test_one_window_of_the_command_is_shorter_than_the_wait_of_a_run() -> None:
    """A run that stores the bytes of a file under removal waits longer than one window with the recording of its result.

    The command has no limits of its own: it works under the purge policy. The attempts to record a
    result share one disposition budget, so the two budgets together bound one window.
    """
    policy = retention_leftovers._POLICY
    assert policy is retention_purge._POLICY
    assert policy.batch_seconds + policy.disposition_seconds < RunPayloadPolicy().operation_seconds
