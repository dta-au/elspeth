"""Unit tests for the CLI purge command.

Payload purge is not available in this release: ``elspeth purge`` refuses with
an owned error, exits non-zero, and changes nothing in the audit database or
the payload store. The scenario below is shared with the PostgreSQL proof in
``tests/testcontainer/core/test_purge_refusal_postgres.py``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import typer
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import _validate_existing_sqlite_db_url, app
from elspeth.contracts import Determinism, NodeType, ReproducibilityGrade, RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import metadata, nodes_table, rows_table, run_coordination_table, runs_table
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.audit_hashing import fake_sha256

runner = CliRunner()

# Argument sets an operator or a scheduled job could pass. Every one of them
# would delete the seeded payload, or report it, on a release that purges.
PURGE_ARGUMENT_SETS: Mapping[str, tuple[str, ...]] = {
    "retention-from-settings": ("--yes",),
    "explicit-retention": ("--yes", "--retention-days", "1"),
    "dry-run": ("--dry-run",),
    "unknown-option": ("--yes", "--no-such-option"),
}


def _write_settings(settings_path: Path, *, landscape_url: str, payload_dir: Path) -> None:
    """Write a settings file a purging release would accept and act on."""
    settings_path.write_text(
        f"""
landscape:
  url: "{landscape_url}"
payload_store:
  backend: filesystem
  base_path: "{payload_dir}"
  retention_days: 1
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      on_validation_failure: discard
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
""",
        encoding="utf-8",
    )


def _seed_expired_run(db_url: str, payload_dir: Path) -> str:
    """Store one payload and record it as the source row of a run completed long ago."""
    payload_ref = FilesystemPayloadStore(payload_dir).store(b"payload of a run completed thirty days ago")
    run_id = f"purge-refusal-{uuid4().hex}"
    node_id = f"source-{uuid4().hex}"
    completed_at = datetime.now(UTC) - timedelta(days=30)
    db = LandscapeDB.from_url(db_url, create_tables=True)
    try:
        with db.write_connection() as conn:
            conn.execute(
                runs_table.insert().values(
                    run_id=run_id,
                    started_at=completed_at - timedelta(minutes=5),
                    completed_at=completed_at,
                    config_hash=fake_sha256("cfg"),
                    settings_json="{}",
                    canonical_version="sha256-rfc8785-v1",
                    status=RunStatus.COMPLETED,
                    reproducibility_grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE.value,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            conn.execute(run_coordination_table.insert().values(run_id=run_id, updated_at=completed_at))
            conn.execute(
                nodes_table.insert().values(
                    node_id=node_id,
                    run_id=run_id,
                    plugin_name="csv",
                    node_type=NodeType.SOURCE,
                    plugin_version="1.0.0",
                    determinism=Determinism.IO_READ,
                    config_hash=fake_sha256("node_cfg"),
                    config_json="{}",
                    registered_at=completed_at,
                )
            )
            conn.execute(
                rows_table.insert().values(
                    row_id=f"row-{uuid4().hex}",
                    run_id=run_id,
                    source_node_id=node_id,
                    row_index=0,
                    source_row_index=0,
                    ingest_sequence=0,
                    source_data_hash=fake_sha256("row"),
                    source_data_ref=payload_ref,
                    created_at=completed_at,
                )
            )
    finally:
        db.close()
    return payload_ref


def _database_rows(db_url: str) -> dict[str, list[tuple[object, ...]]]:
    """Every row of every audit table, in primary-key order."""
    db = LandscapeDB.from_url(db_url, create_tables=False, read_only=True)
    try:
        with db.connection() as conn:
            return {
                table.name: [tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key.columns))]
                for table in metadata.sorted_tables
            }
    finally:
        db.close()


def _file_digests(directory: Path) -> dict[str, str]:
    """Relative path to content digest for every file below ``directory``."""
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def assert_purge_refuses_and_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_url: str,
    purge_args: tuple[str, ...],
    sqlite_dir: Path | None = None,
) -> None:
    """Seed an expired run whose payload a purge would delete; prove the command refuses and leaves both stores as they were."""
    payload_dir = tmp_path / "payloads"
    payload_ref = _seed_expired_run(db_url, payload_dir)
    _write_settings(tmp_path / "settings.yaml", landscape_url=db_url, payload_dir=payload_dir)
    rows_before = _database_rows(db_url)
    payloads_before = _file_digests(payload_dir)
    sqlite_files_before = _file_digests(sqlite_dir) if sqlite_dir is not None else None
    assert any(payload_ref in path for path in payloads_before), "positive control: the seeded payload is stored"

    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["--no-dotenv", "purge", *purge_args])

    assert result.exit_code == 1, result.output
    assert "not available in this release" in result.output
    assert _file_digests(payload_dir) == payloads_before
    if sqlite_dir is not None:
        assert _file_digests(sqlite_dir) == sqlite_files_before
    assert _database_rows(db_url) == rows_before


class TestPurgeRefusal:
    """``elspeth purge`` refuses on every argument set and touches nothing."""

    @pytest.mark.parametrize("purge_args", list(PURGE_ARGUMENT_SETS.values()), ids=list(PURGE_ARGUMENT_SETS))
    def test_purge_refuses_and_leaves_a_sqlite_store_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purge_args: tuple[str, ...]
    ) -> None:
        sqlite_dir = tmp_path / "state"
        sqlite_dir.mkdir()
        assert_purge_refuses_and_changes_nothing(
            tmp_path,
            monkeypatch,
            db_url=f"sqlite:///{sqlite_dir / 'audit.db'}",
            purge_args=purge_args,
            sqlite_dir=sqlite_dir,
        )

    def test_purge_refuses_with_a_database_flag_and_leaves_the_store_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sqlite_dir = tmp_path / "state"
        sqlite_dir.mkdir()
        db_path = sqlite_dir / "audit.db"
        assert_purge_refuses_and_changes_nothing(
            tmp_path,
            monkeypatch,
            db_url=f"sqlite:///{db_path}",
            purge_args=("--database", str(db_path), "--payload-dir", str(tmp_path / "payloads"), "--yes", "--retention-days", "1"),
            sqlite_dir=sqlite_dir,
        )

    def test_purge_refusal_is_the_owned_error_and_nothing_else(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.retention.availability import PurgeUnavailableError

        monkeypatch.chdir(tmp_path)
        result = runner.invoke(app, ["--no-dotenv", "purge", "--yes"])

        assert result.exit_code == 1
        assert result.output == f"Error: {PurgeUnavailableError()}\n"

    def test_purge_refuses_before_reading_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A malformed settings file is never read: the refusal is the whole output."""
        (tmp_path / "settings.yaml").write_text("landscape: [unterminated\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        result = runner.invoke(app, ["--no-dotenv", "purge", "--dry-run"])

        assert result.exit_code == 1
        assert "not available in this release" in result.output
        assert "settings.yaml" not in result.output
        assert "YAML" not in result.output

    def test_purge_help_exits_zero_and_lists_no_purge_options(self) -> None:
        result = runner.invoke(app, ["--no-dotenv", "purge", "--help"])

        assert result.exit_code == 0
        assert "not available in this release" in result.output
        for retired_option in ("--retention-days", "--payload-dir", "--database", "--dry-run", "--yes"):
            assert retired_option not in result.output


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
