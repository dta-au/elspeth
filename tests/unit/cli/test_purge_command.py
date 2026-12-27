"""Payload maintenance refuses before parsing command paths or opening a store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import typer
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import _validate_existing_sqlite_db_url, app
from elspeth.config_loading import load_settings, load_store_settings
from elspeth.contracts import ReproducibilityGrade
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.journal import LandscapeJournal
from elspeth.core.landscape.schema import metadata
from elspeth.core.payload_ledger import activation
from tests.fixtures.public_purge import enrolled_deployment

runner = CliRunner()
REFUSAL = "Payload cleanup is unavailable in this build, so no files were removed.\n"


def _database_rows(db: LandscapeDB) -> dict[str, list[tuple[object, ...]]]:
    """Every row of every audit table, in primary-key order."""
    with db.read_only_connection() as conn:
        return {
            table.name: [tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key.columns))]
            for table in metadata.tables.values()
        }


def tree_listing(root: Path) -> dict[str, tuple[str, str, int]]:
    """Every entry below ``root``: kind, content digest (files) and modification time in nanoseconds.

    A created directory or file, a deleted one, a rewritten one and a touched one
    (an SQLite open that writes its header, a mkdir of the payload root) all change
    this listing.
    """
    listing: dict[str, tuple[str, str, int]] = {}
    for path in sorted(root.rglob("*")):
        stat = path.stat()
        if path.is_dir():
            listing[str(path.relative_to(root))] = ("dir", "", stat.st_mtime_ns)
        else:
            listing[str(path.relative_to(root))] = ("file", hashlib.sha256(path.read_bytes()).hexdigest(), stat.st_mtime_ns)
    return listing


def assert_refused(command: list[str], env: dict[str, str] | None = None) -> None:
    result = runner.invoke(app, command, env=env, catch_exceptions=False)
    assert result.exit_code == 2, (command, result.output, result.exception)
    assert result.stdout == ""
    assert result.stderr == REFUSAL


@pytest.mark.parametrize(
    "root", [[], ["--managed"], ["--no-dotenv"], ["--env-file", "missing.env"], ["--managed", "--env-file", "missing.env"]]
)
@pytest.mark.parametrize(
    "command",
    [
        ["purge"],
        ["purge", "--settings", "missing.yaml"],
        ["purge", "--settings", "missing.yaml", "--yes", "--retention-days", "90"],
        ["purge", "--dry-run", "--settings", "missing.yaml"],
        ["purge", "--dry-run", "--yes"],
        ["purge", "--retention-days", "invalid"],
        ["reconcile-payloads"],
        ["reconcile-payloads", "--settings", "missing.yaml"],
        ["reconcile-payloads", "--settings", "missing.yaml", "--delete"],
        ["reconcile-payloads", "--delete", "--yes", "--database-is-current", "--min-age-hours", "1", "--settings", "missing.yaml"],
        ["reconcile-payloads", "--yes"],
        ["reconcile-payloads", "--database-is-current"],
    ],
)
def test_maintenance_refuses_before_io(root: list[str], command: list[str]) -> None:
    stat = os.stat

    def guard(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if str(path) in {"missing.env", "missing.yaml"}:
            pytest.fail(f"Inspected {path} before refusal")
        return stat(path, *args, **kwargs)

    with (
        patch("os.stat", side_effect=guard),
        patch("elspeth.cli.activation_configured", side_effect=AssertionError("activation")),
        patch("elspeth.cli._load_dotenv", side_effect=AssertionError("dotenv")),
        patch("elspeth.cli.load_settings", side_effect=AssertionError("settings")),
        patch("typer.confirm", side_effect=AssertionError("prompt")),
        patch.object(LandscapeDB, "from_url", side_effect=AssertionError("database")),
    ):
        assert_refused([*root, *command])


def assert_managed_purge(tmp_path: Path, landscape_url: str) -> None:
    with enrolled_deployment(landscape_url, tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=100)
        case.published_run("recent", b"new", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=1)
        rows, tree = _database_rows(case.db), tree_listing(tmp_path)
        command = ["--managed", "purge", "--settings", str(case.settings)]
        for args in ([], ["--yes"], ["--dry-run"], ["--yes", "--retention-days", "1"]):
            assert_refused([*command, *args], case.env)
            assert tree_listing(tmp_path) == tree
            assert _database_rows(case.db) == rows
        for data in (b"old", b"new"):
            assert case.store.retrieve(hashlib.sha256(data).hexdigest()) == data


def test_managed_purge_sqlite(tmp_path: Path) -> None:
    assert_managed_purge(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_purge_needs_no_host_file_and_is_refused_before_any_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = Path.read_text

    def guard(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.is_relative_to("/etc") or path == Path("/proc/sys/kernel/random/boot_id"):
            pytest.fail(f"Read host identity from {path}")
        return read(path, *args, **kwargs)

    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        before = _database_rows(case.db)
        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_text", guard)
            assert_refused(["--managed", "purge", "--settings", str(case.settings), "--yes"], case.env)
        assert _database_rows(case.db) == before


@pytest.mark.parametrize("value", [90, True, 1.0, "1"])
def test_managed_purge_refuses_even_explicit_default_retention(tmp_path: Path, value: object) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True)
        config = yaml.safe_load(case.settings.read_text())
        config["landscape"]["url"] = case.landscape_url
        config["payload_store"]["retention_days"] = value
        case.settings.write_text(yaml.safe_dump(config))
        before = _database_rows(case.db)
        assert_refused(["--managed", "purge", "--settings", str(case.settings), "--yes"], case.env)
        for loader in (load_store_settings, load_settings):
            with pytest.raises(ValueError, match=r"Remove payload_store\.retention_days because this build cannot clean up payloads"):
                loader(case.settings)
        assert _database_rows(case.db) == before
        assert case.store.retrieve(hashlib.sha256(b"old").hexdigest()) == b"old"


def assert_purge_journal(tmp_path: Path, url: str) -> None:
    journal = tmp_path / "operations.jsonl"
    with enrolled_deployment(url, tmp_path) as case:
        config = yaml.safe_load(case.settings.read_text())
        config["landscape"].update(dump_to_jsonl=True, dump_to_jsonl_path=str(journal), dump_to_jsonl_fail_on_error=True)
        case.settings.write_text(yaml.safe_dump(config))
        case.published_run("old", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=100)

    before = tree_listing(tmp_path)
    with patch.object(LandscapeJournal, "_append_payload_locked", side_effect=AssertionError("journal recovery")):
        for mode in ("--dry-run", "--yes"):
            assert_refused(["--managed", "purge", "--settings", str(case.settings), mode], case.env)
            assert tree_listing(tmp_path) == before


def test_purge_journal_sqlite(tmp_path: Path) -> None:
    assert_purge_journal(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_sqlite_preview_refuses_before_inspection_even_after_shutdown(tmp_path: Path) -> None:
    database = tmp_path / "landscape.db"
    wal, shm = Path(f"{database}-wal"), Path(f"{database}-shm")
    with enrolled_deployment(f"sqlite:///{database}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True)
        args = ["--managed", "purge", "--settings", str(case.settings), "--dry-run"]
        assert wal.stat().st_size > 0 and shm.is_file()
        with patch.object(activation, "inspect_locked_files", side_effect=AssertionError("lock inspection")):
            for live_writer in (True, False):
                if not live_writer:
                    case.db.close()
                    assert not wal.exists() and not shm.exists()
                before = tree_listing(tmp_path)
                assert_refused(args, case.env)
                assert tree_listing(tmp_path) == before
    before = tree_listing(tmp_path)
    with patch.object(activation, "inspect_locked_files", side_effect=AssertionError("lock inspection")):
        assert_refused(args, case.env)
    assert tree_listing(tmp_path) == before


@pytest.mark.parametrize("preview", [True, False], ids=["dry-run", "cancel"])
def test_cold_managed_purge_does_not_create_sidecars(tmp_path: Path, preview: bool) -> None:
    db_path = tmp_path / "landscape.db"
    with enrolled_deployment(f"sqlite:///{db_path}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    before = tree_listing(tmp_path)
    args = ["--managed", "purge", "--settings", str(case.settings)]
    assert_refused([*args, "--dry-run"] if preview else args, case.env)
    assert tree_listing(tmp_path) == before


def test_purge_leaves_a_multiply_linked_payload_untouched_before_and_after_repair(tmp_path: Path) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
        (payload,) = tmp_path.rglob(hashlib.sha256(b"old").hexdigest())
        second = tmp_path / "second-link"
        second.hardlink_to(payload)
        args = ["--managed", "purge", "--settings", str(case.settings), "--yes"]
        assert_refused(args, case.env)
        assert payload.samefile(second)
        second.unlink()
        assert_refused(args, case.env)
        assert payload.read_bytes() == b"old"


@pytest.mark.parametrize("mode", ["--yes", "--dry-run"])
def test_missing_target_is_never_provisioned(tmp_path: Path, mode: str) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text("landscape:\n  url: sqlite:///absent.db\n")
    before = tree_listing(tmp_path)
    assert_refused(["--managed", "purge", "--settings", str(settings), mode])
    assert tree_listing(tmp_path) == before


def test_purge_help_refuses_without_advertising_options() -> None:
    assert_refused(["--managed", "purge", "--help"])


class TestPurgeSqliteUriValidation:
    """``_validate_existing_sqlite_db_url`` serves the other database commands."""

    def test_accepts_existing_file_uri_database(self, tmp_path: Path) -> None:
        """sqlite:///file:/abs/path.db?uri=true should pass when file exists."""
        db_path = tmp_path / "audit.db"
        db_path.touch()
        url = f"sqlite:///file:{db_path}?uri=true"

        _validate_existing_sqlite_db_url(url, source="settings.yaml")

    def test_rejects_missing_file_uri_database(self, tmp_path: Path) -> None:
        """sqlite:///file:/abs/path.db?uri=true should fail when file is missing."""
        db_path = tmp_path / "missing.db"
        url = f"sqlite:///file:{db_path}?uri=true"

        with pytest.raises(typer.Exit):
            _validate_existing_sqlite_db_url(url, source="settings.yaml")

    def test_accepts_file_memory_uri_database(self) -> None:
        """file::memory URI should not be treated as a filesystem path."""
        _validate_existing_sqlite_db_url("sqlite:///file::memory:?cache=shared&uri=true", source="settings.yaml")
