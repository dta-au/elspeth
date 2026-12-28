"""Run a real pipeline on a filesystem payload store, stop it in a step, and resume it.

Every run goes through the CLI, so the store, the admission and the resume are
the ones an operator gets. ``register`` places bytes in the managed store
before a run, as an earlier run or a blob upload does.
"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from click.testing import Result
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    payload_refusals_table,
    payload_uses_table,
    run_coordination_table,
    runs_table,
    sink_effects_table,
    token_outcomes_table,
    token_work_items_table,
    transform_errors_table,
)
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager
from tests.fixtures.landscape import expire_leader_seat, expire_lease, expire_sink_effect_lease
from tests.fixtures.run_payload_admission import active_run_payload, finish_run

OBSERVED = {"schema": {"mode": "observed"}}


class SimulatedCrash(BaseException):
    """Leave a step the way a killed worker does: no plugin or executor handles it."""


def install_transform(monkeypatch: pytest.MonkeyPatch, plugin: type[BaseTransform]) -> None:
    """Offer a test's own step beside the built-in plugins."""
    manager = PluginManager()
    manager.register_builtin_plugins()
    manager.register(create_dynamic_hookimpl([plugin], "elspeth_get_transforms"))
    monkeypatch.setattr("elspeth.plugins.infrastructure.manager.get_shared_plugin_manager", lambda: manager)


@dataclass
class PayloadPipeline:
    root: Path
    config: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls, root: Path, *, on_success: str = "rows", sinks: tuple[str, ...] = ("out",), database_url: str | None = None
    ) -> PayloadPipeline:
        root.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{root / 'landscape.db'}" if database_url is None else database_url
        return cls(
            root,
            {
                "landscape": {"backend": "sqlite" if database_url is None else "postgresql", "url": url},
                "payload_store": {"backend": "filesystem", "base_path": str(root / "payloads")},
                "sources": {
                    "primary": {
                        "plugin": "json",
                        "on_success": on_success,
                        "options": {
                            "path": str(root / "data.jsonl"),
                            "format": "jsonl",
                            "on_validation_failure": "discard",
                            "snapshot_for_resume": True,
                            **OBSERVED,
                        },
                    }
                },
                "sinks": {
                    name: {
                        "plugin": "json",
                        "on_write_failure": "discard",
                        "options": {"path": str(root / f"{name}.jsonl"), "format": "jsonl", **OBSERVED},
                    }
                    for name in sinks
                },
            },
        )

    def source_rows(self, *rows: dict[str, Any]) -> None:
        (self.root / "data.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def transform(self, name: str, plugin: str, *, source: str, on_success: str, on_error: str = "discard", **options: Any) -> None:
        self.config.setdefault("transforms", []).append(
            {
                "name": name,
                "plugin": plugin,
                "input": source,
                "on_success": on_success,
                "on_error": on_error,
                "options": {**OBSERVED, **options},
            }
        )

    @property
    def settings(self) -> Path:
        path = self.root / "settings.yaml"
        path.write_text(yaml.safe_dump(self.config, sort_keys=False), encoding="utf-8")
        return path

    def database(self) -> LandscapeDB:
        return LandscapeDB.from_url(self.config["landscape"]["url"])

    def register(self, content: bytes) -> str:
        """Seed committed membership without making the seed the pipeline under observation."""
        with closing(self.database()) as db:
            store = active_run_payload(db, self.root / "payloads", f"seed-{uuid4().hex}")
            digest = store.store(content)
            finish_run(store)
            return digest

    def lose_refusal(self, decision_key: str) -> None:
        """Delete exactly one saved decision in an isolated SQLite or PostgreSQL database."""
        run_id = self.run_id()
        table = payload_refusals_table
        name = "trg_payload_refusals_delete"
        with closing(self.database()) as db, db.write_connection() as conn:
            if conn.dialect.name == "sqlite":
                restore = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?", (name,)).scalar_one()
                conn.exec_driver_sql(f"DROP TRIGGER {name}")
            else:
                conn.exec_driver_sql(f"ALTER TABLE payload_refusals DISABLE TRIGGER {name}")
                restore = f"ALTER TABLE payload_refusals ENABLE TRIGGER {name}"
            assert conn.execute(table.delete().where(table.c.run_id == run_id, table.c.decision_key == decision_key)).rowcount == 1
            conn.exec_driver_sql(restore)

    def run(self) -> Result:
        return CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(self.settings), "--execute"])

    def crash_in(self, monkeypatch: pytest.MonkeyPatch, plugin: type, *, on_call: int = 1, method: str = "process") -> str:
        """Kill the worker as it enters a step's ``on_call``-th invocation, then lapse its leases."""
        original, calls = vars(plugin)[method], []

        def die(self: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == on_call:
                raise SimulatedCrash
            return original(self, *args, **kwargs)

        with monkeypatch.context() as patched, pytest.raises(SimulatedCrash):
            patched.setattr(plugin, method, die)
            result = self.run()
            pytest.fail(f"The run did not reach the step: {result.output} {result.exception!r}")
        run_id = self.run_id()
        with closing(self.database()) as db:
            self._lapse(db, run_id)
        return run_id

    @staticmethod
    def _lapse(db: LandscapeDB, run_id: str) -> None:
        seat, items = run_coordination_table.c, token_work_items_table.c
        with db.read_only_connection() as conn:
            held = conn.scalar(select(seat.leader_worker_id).where(seat.run_id == run_id))
            leased = conn.scalars(
                select(items.work_item_id).where(items.run_id == run_id, items.status == TokenWorkStatus.LEASED.value)
            ).all()
            effects = conn.scalars(
                select(sink_effects_table.c.effect_id).where(
                    sink_effects_table.c.run_id == run_id,
                    sink_effects_table.c.state != "finalized",
                    sink_effects_table.c.lease_owner.is_not(None),
                )
            ).all()
        if held is not None:
            expire_leader_seat(db, run_id)
        for item in leased:
            expire_lease(db.engine, item)
        for effect in effects:
            expire_sink_effect_lease(db.engine, effect)

    def resume(self, run_id: str) -> Result:
        return CliRunner().invoke(app, ["--no-dotenv", "resume", run_id, "-s", str(self.settings), "--execute"])

    def run_id(self) -> str:
        """The latest pipeline run."""
        with closing(self.database()) as db, db.read_only_connection() as conn:
            run = runs_table.c
            return str(
                conn.execute(
                    select(run.run_id).where(~run.run_id.startswith("seed-")).order_by(run.started_at.desc()).limit(1)
                ).scalar_one()
            )

    def status(self) -> str:
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            return str(conn.scalar(select(runs_table.c.status).where(runs_table.c.run_id == run_id)))

    def rows(self, sink: str = "out") -> list[dict[str, Any]]:
        path = self.root / f"{sink}.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def outcomes(self) -> list[tuple[str, str, str | None]]:
        """Every completed token outcome, without the identities that differ between runs."""
        t = token_outcomes_table.c
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            rows = conn.execute(select(t.outcome, t.path, t.sink_name).where(t.run_id == run_id, t.completed == 1))
            return sorted((row.outcome, row.path, row.sink_name or "") for row in rows)

    def errors(self) -> list[dict[str, Any]]:
        t = transform_errors_table.c
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            found = conn.scalars(select(t.error_details_json).where(t.run_id == run_id).order_by(t.created_at)).all()
        return [json.loads(details) for details in found]

    def refusals(self) -> list[dict[str, Any]]:
        """Return each row or step decision with its original coordinates."""
        table = payload_refusals_table
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            rows = conn.execute(select(table).where(table.c.run_id == run_id).order_by(table.c.decision_key))
            return [dict(row._mapping) | {"evidence": json.loads(row.evidence_json)} for row in rows]

    def uses(self) -> set[tuple[str, str, str, str, str, str]]:
        table = payload_uses_table
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            rows = conn.execute(select(table).where(table.c.owner_kind == "RUN", table.c.owner_id == run_id))
            return {(r.namespace, r.owner_kind, r.owner_id, r.purpose, r.site, r.digest) for r in rows}

    def states(self) -> int:
        run_id = self.run_id()
        with closing(self.database()) as db, db.read_only_connection() as conn:
            return len(conn.execute(select(node_states_table.c.state_id).where(node_states_table.c.run_id == run_id)).all())
