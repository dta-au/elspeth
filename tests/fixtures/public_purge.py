"""A local, freshly enrolled Landscape for managed retention calls."""

from __future__ import annotations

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
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory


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
        factory = make_factory(self.db, payload_store=context.store)
        factory.run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id=run_id,
            payload_admission=context.admission,
            payload_associations=context.associations,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        token = leader_token_for(self.db, run_id)
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=token, reproducibility_grade=grade)
        factory.run_coordination.release_seat(token=token)
        if age_days is not None:
            with self.db.write_connection() as conn:
                completed = read_landscape_decision_time(conn) - timedelta(days=age_days)
                conn.execute(
                    runs.update().where(runs.c.run_id == run_id).values(started_at=completed - timedelta(seconds=1), completed_at=completed)
                )
        header = self.header(run_id)
        assert (header.status, header.payloads_purged_at, header.reproducibility_grade) == (RunStatus.COMPLETED, None, grade)
        with self.db.read_only_connection() as conn:
            evidence = conn.execute(
                select(obligations.c.sha256, obligations.c.critical, obligations.c.retirement_id).where(obligations.c.holder_id == run_id)
            )
            assert set(evidence) == {(sha256(data).hexdigest(), critical, None) for data in contents}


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
            active.require_open_database(db)
            settings = _write_settings(tmp_path, db.engine.dialect.name, root)
            yield PublicPurgeDeployment(db, binding, FilesystemPayloadStore.open_existing(binding), target, settings, landscape_url)
