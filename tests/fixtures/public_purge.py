"""An enrolled Landscape and independent observations for public maintenance refusals."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Row, select

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts import RunStatus
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import metadata, payload_uses_table
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.activation import ActivationTarget, _existing_identity
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.run_payload_admission import finish_run, promoted


@dataclass(frozen=True)
class PublicPurgeDeployment:
    db: LandscapeDB
    binding: PayloadBinding
    store: FilesystemPayloadStore
    target: ActivationTarget
    settings: Path
    landscape_url: str = field(repr=False)

    @property
    def env(self) -> dict[str, str]:
        return {
            "ELSPETH_ACTIVATION_RECORD": str(self.target.record_path),
            "ELSPETH_ACTIVATION_DEPLOYMENT": self.target.deployment_id,
            "ELSPETH_ACTIVATION_GENERATION": str(self.target.generation),
            "PURGE_TEST_URL": self.landscape_url,
        }

    def header(self, run_id: str) -> Row[Any]:
        with self.db.read_only_connection() as conn:
            return conn.execute(select(runs).where(runs.c.run_id == run_id)).one()

    def seat(self, run_id: str) -> Row[Any]:
        with self.db.read_only_connection() as conn:
            return conn.execute(select(seats).where(seats.c.run_id == run_id)).one()

    def published_run(self, run_id: str, *contents: bytes, grade: Grade | None, critical: bool, age_days: int | None = 100) -> None:
        """Publish ledger-only inputs at admission, then use ordinary terminal accounting."""
        context = RunPayloadContext.stage(self.db, root=self.binding.root, run_id=run_id)
        for index, content in enumerate(contents):
            assert context.store.store_as(content, field_name=f"input-{index}", critical=critical) == sha256(content).hexdigest()
        finish_run(context.activate(token=promoted(context)), grade=grade)
        if age_days is not None:
            with self.db.write_connection() as conn:
                completed = read_landscape_decision_time(conn) - timedelta(days=age_days)
                conn.execute(
                    runs.update().where(runs.c.run_id == run_id).values(started_at=completed - timedelta(seconds=1), completed_at=completed)
                )
        header = self.header(run_id)
        assert (header.status, header.reproducibility_grade) == (RunStatus.COMPLETED, grade)
        assert json.loads(header.payload_inputs_json)[2] == sorted(
            [f"input-{i}", sha256(data).hexdigest(), critical] for i, data in enumerate(contents)
        )
        u = payload_uses_table.c
        with self.db.read_only_connection() as conn:
            evidence = conn.execute(select(payload_uses_table).where(u.owner_kind == "RUN", u.owner_id == run_id))
            assert set(evidence.tuples()) == {
                (self.binding.namespace, "RUN", run_id, "CONTENT", "", sha256(data).hexdigest()) for data in contents
            }

    def assert_unchanged(self, command: str, *args: str) -> None:
        root = self.settings.parent
        rows, tree = _database_rows(self.db), tree_listing(root)
        assert_refused(["--managed", command, "--settings", str(self.settings), *args], self.env)
        assert tree_listing(root) == tree
        assert _database_rows(self.db) == rows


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
            listing[str(path.relative_to(root))] = ("file", sha256(path.read_bytes()).hexdigest(), stat.st_mtime_ns)
    return listing


def assert_refused(command: list[str], env: dict[str, str] | None = None) -> None:
    from typer.testing import CliRunner

    from elspeth.cli import app

    result = CliRunner().invoke(app, command, env=env, catch_exceptions=False)
    assert result.exit_code == 2, (command, result.output, result.exception)
    assert result.stdout == ""
    assert result.stderr == REFUSAL


def _write_settings(tmp_path: Path, backend: str, root: Path) -> Path:
    source = tmp_path / "data.csv"
    source.write_text("id,name\n1,alice\n", encoding="utf-8")
    settings = tmp_path / "settings.yaml"
    config = {
        "landscape": {"backend": backend, "url": "${PURGE_TEST_URL}"},
        "payload_store": {"backend": "filesystem", "base_path": str(root)},
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "default",
                "options": {"path": str(source), "on_validation_failure": "discard", "schema": {"mode": "observed"}},
            }
        },
        "sinks": {
            "default": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "output.jsonl"), "schema": {"mode": "observed"}},
            }
        },
    }
    settings.write_text(yaml.safe_dump(config), encoding="utf-8")
    return settings


@contextmanager
def enrolled_deployment(landscape_url: str, tmp_path: Path) -> Iterator[PublicPurgeDeployment]:
    """Provision before first creation, then hold the launch lease through database close."""
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "primary", 2)
    root = tmp_path / "payloads"
    with target.provision(landscape_url, root, fresh_only=True) as cold, LandscapeDB.from_url(landscape_url) as db:
        binding = provision_payload_root(db, root)
        cold.bind(binding)
    with target.launch() as active:
        active.require_landscape(landscape_url)
        active.require_payload_root(root)
        active.require_binding(binding)
        with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
            active.require_current()
            active.require_landscape(db.connection_string)
            assert _existing_identity(db, active._record.stores) == active._record.identity
            settings = _write_settings(tmp_path, db.engine.dialect.name, root)
            yield PublicPurgeDeployment(db, binding, FilesystemPayloadStore.open_existing(binding), target, settings, landscape_url)
