"""Reconciliation never counts, reports or removes files in this build."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from elspeth.contracts import ReproducibilityGrade
from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_ledger.activation import _lock
from elspeth.core.sqlite_inspection import inspect_locked_files
from tests.fixtures.public_purge import PublicPurgeDeployment, _database_rows, assert_refused, enrolled_deployment, tree_listing

_LEFT = b"written by a run that stopped before recording it"
_KEPT = b"recorded by a finished run"


def _command(case: PublicPurgeDeployment, *args: str) -> list[str]:
    return ["--managed", "reconcile-payloads", "--settings", str(case.settings), *args]


def _rows(case: PublicPurgeDeployment) -> dict[str, list[tuple[object, ...]]]:
    # Keep the observation itself from creating SQLite sidecars.
    with _lock(case.target, exclusive=True) as control:
        record = control.read()
        assert record is not None and record.state == "ACTIVE"
        location = record.stores.landscape
        files = () if location.startswith("postgresql://") else (Path(location),)
        with inspect_locked_files(files), LandscapeDB.from_url(case.landscape_url, create_tables=False, read_only=True) as db:
            return _database_rows(db)


def assert_managed_reconcile(tmp_path: Path, landscape_url: str) -> None:
    with enrolled_deployment(landscape_url, tmp_path) as case:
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

    rows = _rows(case)
    for args in (
        (),
        ("--report",),
        ("--min-age-hours", "1"),
        ("--delete",),
        ("--delete", "--yes"),
        ("--delete", "--yes", "--database-is-current"),
    ):
        tree = tree_listing(tmp_path)
        assert_refused(_command(case, *args), case.env)
        assert tree_listing(tmp_path) == tree
        assert _rows(case) == rows
        assert case.store.retrieve(kept) == _KEPT
        assert leftover.read_bytes() == _LEFT and temp.read_bytes() == _LEFT[:9]
        assert note.read_text() == "operator note"


def test_unrecorded_file_with_no_run_is_never_reported_or_removed(tmp_path: Path) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        key = case.store.store(_LEFT)
    for args in ((), ("--delete", "--yes"), ("--delete", "--yes", "--database-is-current")):
        assert_refused(_command(case, *args), case.env)
        assert case.store.retrieve(key) == _LEFT


def test_database_is_current_does_not_authorize_removal_of_newer_files(tmp_path: Path) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("first", _KEPT, grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True)
        key = case.store.store(_LEFT)
    before = tree_listing(tmp_path)
    for args in (("--database-is-current",), ("--delete", "--database-is-current"), ("--delete", "--yes", "--database-is-current")):
        assert_refused(_command(case, *args), case.env)
        assert case.store.retrieve(key) == _LEFT
        assert tree_listing(tmp_path) == before


def test_refusal_precedes_folder_checks_and_sweep(tmp_path: Path) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        key = case.store.store(_LEFT)
        file = case.binding.root / key[:2] / key
    file.parent.chmod(0o770)
    with patch("os.scandir", side_effect=AssertionError("sweep")):
        for args in ((), ("--delete", "--yes")):
            assert_refused(_command(case, *args), case.env)
    assert file.read_bytes() == _LEFT


def test_managed_reconcile_sqlite(tmp_path: Path) -> None:
    assert_managed_reconcile(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_reconcile_help_refuses_without_advertising_options() -> None:
    assert_refused(["--managed", "reconcile-payloads", "--help"])
