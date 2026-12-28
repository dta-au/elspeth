"""A CSV append stream gets its origin from the first real publication."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event, update

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.stores import MockPayloadStore
from tests.unit.engine.test_sink_effect_executor import _execution_request
from tests.unit.engine.test_sink_effect_virtual_predecessor import _members_with_payloads


def _sink(path: Path) -> CSVSink:
    return inject_write_failure(CSVSink({"path": str(path), "mode": "append", "encoding": "ascii", "schema": {"mode": "observed"}}))


@pytest.mark.parametrize("shared", [True, False])
def test_first_publication_skips_virtual_effects(tmp_path: Path, shared: bool) -> None:
    db = make_landscape_db()
    path = tmp_path / "file.csv"
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run, sink, members = _members_with_payloads(factory, [{"id": "é"}, {"id": "a"}, {"id": "b", "name": "full"}])
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="writer", coordination_token=leader_token_for(db, run))
        virtual = coordinator.execute(_execution_request(run, sink, members[:1]), _sink(path))
        assert virtual.effect.publication_performed is False
        assert not path.exists()
        if shared:
            path.write_text("id,name\n0,\n")
        published = coordinator.execute(_execution_request(run, sink, members[1:2]), _sink(path))
        assert published.effect.publication_performed is True
        last = coordinator.execute(_execution_request(run, sink, members[2:]), _sink(path))
        assert last.effect.publication_performed is shared
        with path.open(newline="") as stream:
            assert list(csv.reader(stream)) == ([["id", "name"], ["0", ""], ["a", ""], ["b", "full"]] if shared else [["id"], ["a"]])
    finally:
        db.close()


def test_first_publication_lookup_uses_the_unique_member_binding(tmp_path: Path) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run, sink, members = _members_with_payloads(factory, [{"id": 1}, {"id": 2}])
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="writer", coordination_token=leader_token_for(db, run))
        coordinator.execute(_execution_request(run, sink, members[:1]), _sink(tmp_path / "out.csv"))
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if "FROM sink_effect_members JOIN sink_effects ON" in statement:
                statements.append((statement, parameters))

        event.listen(db.engine, "before_cursor_execute", record)
        last = coordinator.execute(_execution_request(run, sink, members[1:]), _sink(tmp_path / "out.csv"))
        [(statement, params)] = statements
        with db.read_only_connection() as conn:
            plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)]
        assert any(
            "SEARCH sink_effect_members USING INDEX uq_sink_effect_member_binding" in line and "token_id=?" in line for line in plan
        ), plan
        assert any("SEARCH sink_effects USING INDEX" in line and "effect_id=?" in line for line in plan), plan
        with pytest.raises(AuditIntegrityError, match="no finalized publication"):
            factory.execution.sink_effects.first_publication(last.effect, replace(members[0], token_id="missing"))
    finally:
        db.close()


@pytest.mark.parametrize("damage", ["absent", "flipped", "wrong_effect"])
def test_first_publication_requires_intact_evidence(tmp_path: Path, damage: str) -> None:
    db = make_landscape_db()
    try:
        path = tmp_path / "out.csv"
        factory = make_factory(db, payload_store=MockPayloadStore())
        run, sink, members = _members_with_payloads(factory, [{"id": 1}, {"id": 2}])
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="writer", coordination_token=leader_token_for(db, run))
        first = coordinator.execute(_execution_request(run, sink, members[:1]), _sink(path)).effect
        before = path.read_bytes()
        assert first.plan_json is not None
        plan = json.loads(first.plan_json)
        if damage == "absent":
            del plan["safe_evidence"]["predecessor_exists"]
        elif damage == "flipped":
            plan["safe_evidence"]["predecessor_exists"] = True
        else:
            plan["effect_id"] = "b" * 64
        with db.engine.begin() as conn:
            conn.execute(
                update(sink_effects_table).where(sink_effects_table.c.effect_id == first.effect_id).values(plan_json=json.dumps(plan))
            )
        with pytest.raises(AuditIntegrityError):
            coordinator.execute(_execution_request(run, sink, members[1:]), _sink(path))
        assert path.read_bytes() == before
    finally:
        db.close()
