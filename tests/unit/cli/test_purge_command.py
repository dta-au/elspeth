"""Managed purge on a pinned deployment with idle SQLite and online PostgreSQL previews."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import typer
import yaml
from sqlalchemy import select
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from elspeth.cli import _validate_existing_sqlite_db_url, app
from elspeth.contracts import ReproducibilityGrade
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.journal import LandscapeJournal
from elspeth.core.landscape.schema import metadata, sidecar_journal_outbox_table, sidecar_journal_receipts_table
from elspeth.core.payload_ledger import activation
from elspeth.core.payload_ledger.activation import ActivationError
from elspeth.core.retention.purge import PurgeManager
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment

runner = CliRunner()


def _write_settings(settings_path: Path, *, landscape_url: str, payload_dir: Path) -> None:
    """Write the target explicitly without creating either store."""
    settings_path.write_text(
        f"""
landscape:
  backend: {make_url(landscape_url).get_backend_name()}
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
      schema: {{mode: observed}}
      on_validation_failure: discard
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema: {{mode: observed}}
""",
        encoding="utf-8",
    )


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


def assert_managed_purge(tmp_path: Path, landscape_url: str) -> None:
    """All refusals and previews face the same data the final command removes."""
    with ExitStack() as clients:
        case = clients.enter_context(enrolled_deployment(landscape_url, tmp_path))
        config = yaml.safe_load(case.settings.read_text())
        config["payload_store"]["retention_days"] = 60
        case.settings.write_text(yaml.safe_dump(config))
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=70)
        case.published_run("recent", b"new", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=30)
        other = _assert_refusals(case, tmp_path)
        sqlite = case.db.engine.dialect.name == "sqlite"
        if sqlite:
            clients.close()
        _assert_previews(case, tmp_path, other)
        if sqlite:
            clients.enter_context(case.target.launch())
            db = clients.enter_context(LandscapeDB.from_url(landscape_url, create_tables=False))
            case = replace(case, db=db)

        for args, removed, retained in [
            ((), "expired", "recent"),
            (("--retention-days", "1"), "recent", None),
        ]:
            result = runner.invoke(app, ["--managed", "purge", "--settings", str(case.settings), "--yes", *args], env=case.env)
            assert result.exit_code == 0, (result.output, result.exception)
            assert "Physical removals 1" in result.output
            assert case.header(removed).payloads_purged_at is not None
            if retained:
                assert case.header(retained).payloads_purged_at is None
                assert case.store.retrieve(hashlib.sha256(b"new").hexdigest()) == b"new"
        for data in (b"old", b"new"):
            assert not case.store.exists(hashlib.sha256(data).hexdigest())


def _assert_refusals(case: PublicPurgeDeployment, tmp_path: Path) -> Path:
    shared = tmp_path / "shared.yaml"
    other = tmp_path / "other.yaml"
    config = yaml.safe_load(case.settings.read_text())
    config["payload_store"]["shared"] = True
    shared.write_text(yaml.safe_dump(config))
    config["payload_store"]["shared"] = False
    config["payload_store"]["base_path"] = str(tmp_path / "missing-payloads")
    other.write_text(yaml.safe_dump(config))
    for data in (b"old", b"new"):
        assert case.store.retrieve(hashlib.sha256(data).hexdigest()) == data
    rows = _database_rows(case.db)
    tree = tree_listing(tmp_path)

    def unchanged() -> None:
        assert _database_rows(case.db) == rows
        assert tree_listing(tmp_path) == tree

    def refuse(*args: str, managed: bool = True, settings: Path = case.settings, pin: dict[str, str | None] | None = None) -> None:
        command = ["purge", "--settings", str(settings), *args]
        env: dict[str, str | None] = dict(case.env)
        if pin is not None:
            env.update(pin)
        result = runner.invoke(app, ["--managed" if managed else "--no-dotenv", *command], env=env)
        assert result.exit_code in {1, 2} and isinstance(result.exception, SystemExit), (command, result.output, result.exception)
        assert result.output, command
        unchanged()

    stale = replace(case.target, generation=case.target.generation - 1)
    with pytest.raises(ActivationError):
        PurgeManager(case.db, case.store).purge_payloads(target=stale, retention_days=1, actor_id="operator")
    unchanged()

    refuse()
    refuse("--yes", "--dry-run")
    refuse("--yes", "--database", "audit.db")
    refuse("--yes", "--payload-dir", str(case.binding.root))
    refuse("--yes", "--retention-days", "-1")
    refuse("--yes", "--retention-days", "0")
    refuse("--yes", "--retention-days", "invalid")
    refuse("--yes", settings=shared)
    refuse("--yes", settings=other)
    refuse("--yes", managed=False)
    no_pin: dict[str, str | None] = {name: None for name in case.env if name.startswith("ELSPETH_ACTIVATION_")}
    refuse("--yes", managed=False, pin=no_pin)
    refuse("--yes", pin=no_pin)
    refuse("--yes", pin={"ELSPETH_ACTIVATION_GENERATION": None})
    refuse("--yes", pin={"ELSPETH_ACTIVATION_DEPLOYMENT": "other"})
    refuse("--yes", pin={"ELSPETH_ACTIVATION_GENERATION": str(stale.generation)})
    refuse("--yes", pin={"ELSPETH_ACTIVATION_RECORD": str(tmp_path / "control" / "unbound")})
    return other


def _assert_previews(case: PublicPurgeDeployment, tmp_path: Path, other: Path) -> None:
    def snapshot() -> dict[str, list[tuple[object, ...]]]:
        with (
            case.target.launch(inspect_only=True),
            LandscapeDB.from_url(case.landscape_url, create_tables=False, read_only=True) as db,
        ):
            return _database_rows(db)

    tree = tree_listing(tmp_path)
    rows = snapshot()
    assert tree_listing(tmp_path) == tree
    stale = {**case.env, "ELSPETH_ACTIVATION_GENERATION": str(case.target.generation - 1)}
    for settings, env in [(other, case.env), (case.settings, stale)]:
        result = runner.invoke(app, ["--managed", "purge", "--settings", str(settings), "--dry-run"], env=env)
        assert result.exit_code in {1, 2} and isinstance(result.exception, SystemExit), (result.output, result.exception)
        assert result.output
        assert tree_listing(tmp_path) == tree
        assert snapshot() == rows

    for args, count in [((), 1), (("--retention-days", "1"), 2)]:
        result = runner.invoke(app, ["--managed", "purge", "--settings", str(case.settings), "--dry-run", *args], env=case.env)
        assert result.exit_code == 0, (result.output, result.exception)
        assert f"Dry run. {count} eligible associations" in result.output
        assert tree_listing(tmp_path) == tree
        assert snapshot() == rows


@pytest.mark.parametrize("known", [True, False], ids=["no host files", "no process identity"])
def test_purge_needs_no_host_file_and_is_refused_before_any_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: bool) -> None:
    """An image without /etc/machine-id can purge. A process that cannot be identified changes nothing, so no run waits for it."""
    read = Path.read_text

    def without(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.is_relative_to("/etc") or (not known and path == Path("/proc/sys/kernel/random/boot_id")):
            raise FileNotFoundError(path)
        return read(path, *args, **kwargs)

    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
        before = _database_rows(case.db)
        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_text", without)
            result = runner.invoke(app, ["--managed", "purge", "--settings", str(case.settings), "--yes"], env=case.env)
        if known:
            assert result.exit_code == 0 and "Physical removals 1" in result.output, (result.output, result.exception)
            assert not case.store.exists(hashlib.sha256(b"old").hexdigest())
        else:
            assert result.exit_code == 1 and "Cannot establish local payload executor identity" in result.output, result.output
            # Only the short preference that a purge takes before its window is recorded.
            assert {**_database_rows(case.db), "payload_purge_intents": []} == before
            assert case.store.retrieve(hashlib.sha256(b"old").hexdigest()) == b"old"


def test_managed_purge_sqlite(tmp_path: Path) -> None:
    assert_managed_purge(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


@pytest.mark.parametrize("invalid", [True, 1.0, "1"])
def test_managed_purge_requires_integer_retention_in_settings(tmp_path: Path, invalid: object) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True)
        config = yaml.safe_load(case.settings.read_text())
        config["payload_store"]["retention_days"] = invalid
        case.settings.write_text(yaml.safe_dump(config))
        before = _database_rows(case.db)
        result = runner.invoke(app, ["--managed", "purge", "--settings", str(case.settings), "--yes"], env=case.env)
        assert result.exit_code in {1, 2} and isinstance(result.exception, SystemExit), (result.output, result.exception)
        assert _database_rows(case.db) == before
        assert case.store.retrieve(hashlib.sha256(b"old").hexdigest()) == b"old"


def assert_purge_journal(tmp_path: Path, url: str) -> None:
    """Preview never drains. Confirmed purge must honor the configured recovery policy and journal owner."""
    journal = tmp_path / "operations.jsonl"
    owner = hashlib.sha256(str(journal.resolve()).encode()).hexdigest()
    with enrolled_deployment(url, tmp_path) as case:
        config = yaml.safe_load(case.settings.read_text())
        config["landscape"].update(dump_to_jsonl=True, dump_to_jsonl_path=str(journal), dump_to_jsonl_fail_on_error=True)
        case.settings.write_text(yaml.safe_dump(config))
        for name, days in (("old", 100), ("recent", 10)):
            case.published_run(name, name.encode(), grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=days)

    command = ["--managed", "purge", "--settings", str(case.settings)]
    outbox = sidecar_journal_outbox_table.c
    receipts = sidecar_journal_receipts_table.c
    # Empty startup recovery still checks the checkpoint. Fail only actual appends.
    with patch.object(LandscapeJournal, "_append_payload_locked", side_effect=OSError("journal unavailable")):
        first = runner.invoke(app, [*command, "--yes"], env=case.env)
        assert first.exit_code == 0, (first.output, first.exception)
        with case.target.launch(), LandscapeDB.from_url(url, create_tables=False) as db:
            active = replace(case, db=db)
            assert active.header("old").payloads_purged_at is not None
            assert active.header("recent").payloads_purged_at is None
            with db.read_only_connection() as conn:
                pending = set(conn.execute(select(outbox.journal_owner, outbox.batch_id)))
            assert {key for key, _ in pending} == {owner}

        before = tree_listing(tmp_path)
        preview = runner.invoke(app, [*command, "--dry-run"], env=case.env)
        assert preview.exit_code == 0, (preview.output, preview.exception)
        assert tree_listing(tmp_path) == before
        followup = [*command, "--retention-days", "1", "--yes"]
        refused = runner.invoke(app, followup, env=case.env)
        assert refused.exit_code == 1 and "Purge stopped" in refused.output

    with case.target.launch(), LandscapeDB.from_url(url, create_tables=False) as db:
        assert replace(case, db=db).header("recent").payloads_purged_at is None
        with db.read_only_connection() as conn:
            assert set(conn.execute(select(outbox.journal_owner, outbox.batch_id))) == pending
    retry = runner.invoke(app, followup, env=case.env)
    assert retry.exit_code == 0, (retry.output, retry.exception)
    with case.target.launch(), LandscapeDB.from_url(url, create_tables=False, dump_to_jsonl=True, dump_to_jsonl_path=str(journal)) as db:
        assert replace(case, db=db).header("recent").payloads_purged_at is not None
        with db.read_only_connection() as conn:
            assert conn.execute(select(outbox.batch_id)).first() is None
            delivered = set(conn.execute(select(receipts.journal_owner, receipts.batch_id)))
    records = [json.loads(line) for line in journal.read_bytes().splitlines()]
    assert pending < delivered == {(owner, row["journal_batch_id"]) for row in records}
    for name in ("payload_purge_intents", "payload_obligations"):
        assert any(name in row["statement"] for row in records)


def test_purge_journal_sqlite(tmp_path: Path) -> None:
    assert_purge_journal(tmp_path, f"sqlite:///{tmp_path / 'landscape.db'}")


def test_sqlite_preview_requires_idle_deployment_and_retries_after_shutdown(tmp_path: Path) -> None:
    database = tmp_path / "landscape.db"
    wal, shm = Path(f"{database}-wal"), Path(f"{database}-shm")
    with enrolled_deployment(f"sqlite:///{database}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
        args = ["--managed", "purge", "--settings", str(case.settings), "--dry-run"]
        env = case.env
        assert wal.stat().st_size > 0 and shm.is_file()
        with patch.object(activation, "inspect_locked_files", wraps=activation.inspect_locked_files) as inspect:
            for live_writer in (True, False):
                if not live_writer:
                    case.db.close()
                    assert not wal.exists() and not shm.exists()
                baseline = tree_listing(tmp_path)
                result = runner.invoke(app, args, env=env)
                inspect.assert_not_called()
                assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
                assert "SQLite preview requires an idle deployment" in result.output
                assert "stop all managed clients and retry" in result.output
                assert tree_listing(tmp_path) == baseline
    baseline = tree_listing(tmp_path)
    with patch.object(activation, "inspect_locked_files", wraps=activation.inspect_locked_files) as inspect:
        result = runner.invoke(app, args, env=env)
        inspect.assert_called_once_with((database,))
    assert result.exit_code == 0 and "Dry run. 1 eligible associations" in result.output, (result.output, result.exception)
    assert tree_listing(tmp_path) == baseline


@pytest.mark.parametrize("preview", [True, False], ids=["dry-run", "cancel"])
def test_cold_managed_purge_does_not_create_sidecars(tmp_path: Path, preview: bool) -> None:
    db_path = tmp_path / "landscape.db"
    with enrolled_deployment(f"sqlite:///{db_path}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
        args = ["--managed", "purge", "--settings", str(case.settings)]
        env = case.env
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    before = tree_listing(tmp_path)
    if preview:
        result = runner.invoke(app, [*args, "--dry-run"], env=env)
        assert result.exit_code == 0 and "1 eligible" in result.output, (result.output, result.exception)
    else:
        result = runner.invoke(app, args, env=env, input="n\n")
        assert result.exit_code == 1 and "Aborted" in result.output, (result.output, result.exception)
    assert tree_listing(tmp_path) == before


def test_purge_names_a_payload_that_is_not_one_file_and_finishes_after_its_repair(tmp_path: Path) -> None:
    with enrolled_deployment(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path) as case:
        case.published_run("expired", b"old", grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE, critical=True, age_days=90)
        digest = hashlib.sha256(b"old").hexdigest()
        (payload,) = tmp_path.rglob(digest)
        second = tmp_path / "second-link"
        second.hardlink_to(payload)
        args = ["--managed", "purge", "--settings", str(case.settings), "--yes"]

        stopped = runner.invoke(app, args, env=case.env)

        assert stopped.exit_code == 1 and isinstance(stopped.exception, SystemExit), (stopped.output, stopped.exception)
        assert "Purge stopped: Expected a single regular payload file at" in stopped.output
        assert digest in stopped.output
        assert payload.read_bytes() == b"old"
        second.unlink()
        finished = runner.invoke(app, args, env=case.env)
        assert finished.exit_code == 0, (finished.output, finished.exception)
        assert not payload.exists()


@pytest.mark.parametrize("mode", ["--yes", "--dry-run"])
def test_missing_target_is_never_provisioned(tmp_path: Path, mode: str) -> None:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    settings = tmp_path / "settings.yaml"
    _write_settings(settings, landscape_url=f"sqlite:///{tmp_path / 'absent.db'}", payload_dir=tmp_path / "payloads")
    before = tree_listing(tmp_path)
    result = runner.invoke(
        app,
        ["--managed", "purge", "--settings", str(settings), mode],
        env={
            "ELSPETH_ACTIVATION_RECORD": str(control / "record"),
            "ELSPETH_ACTIVATION_DEPLOYMENT": "primary",
            "ELSPETH_ACTIVATION_GENERATION": "1",
        },
    )
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert tree_listing(tmp_path) == before


def test_purge_help_lists_managed_options_only() -> None:
    result = runner.invoke(app, ["--managed", "purge", "--help"])

    assert result.exit_code == 0, result.output
    for option in ("--settings", "--retention-days", "--dry-run", "--yes"):
        assert option in result.output
    for retired_option in ("--payload-dir", "--database"):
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
