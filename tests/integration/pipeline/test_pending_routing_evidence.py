"""Parked routing failures must still match their producer before sink delivery."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RoutingMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import edges_table, node_states_table, routing_events_table, runs_table
from tests.integration.pipeline.test_expand_width_fence import _UNBOUND_YAML, _build_and_run
from tests.integration.pipeline.test_scheduler_plugin_dispositions import _run_pipeline
from tests.unit.core.landscape import test_quarantine_ingest as quarantine

harness = quarantine.harness


@pytest.mark.parametrize("damage", ["missing-event", "other-ref", "other-pair", "other-error", "duplicate-field", "wrong-edge"])
def test_corrupt_source_decision_prevents_pending_claim(harness: quarantine._Harness, damage: str) -> None:
    quarantine._ingest(harness, {"id": "abc"})
    changes = {
        "missing-event": routing_events_table.delete(),
        "other-ref": routing_events_table.update().values(reason_ref="a" * 64),
        "other-pair": routing_events_table.update().values(reason_hash="b" * 64, reason_ref="b" * 64),
        "other-error": node_states_table.update().values(error_json='{"exception":"different","type":"ValidationError"}'),
        "duplicate-field": node_states_table.update().values(
            error_json='{"exception":"conflicting","exception":"id: [int_parsing]","type":"ValidationError"}'
        ),
        "wrong-edge": edges_table.update().values(label="__error_other__"),
    }
    with harness.db.write_connection() as conn:
        assert conn.execute(changes[damage]).rowcount == 1
    before = quarantine._snapshot(harness)
    with pytest.raises(AuditIntegrityError):
        harness.factory.scheduler.claim_pending_sink(
            coordination_token=harness.leader,
            lease_owner=harness.leader.worker_id,
            lease_seconds=60,
            sink_ids={"bad": "sink_bad"},
            edge_ids={("source", "__quarantine__"): harness.edge_id},
        )
    assert quarantine._snapshot(harness) == before


@pytest.mark.parametrize("hash_only", [False, True], ids=["with-ref", "audit-only-hash"])
def test_source_decision_with_substitutions_can_be_claimed(harness: quarantine._Harness, hash_only: bool) -> None:
    result = quarantine._ingest(harness, {"id": object()})
    if hash_only:
        with harness.db.write_connection() as conn:
            assert conn.execute(select(runs_table.c.payload_mode)).scalar_one() == PayloadRunMode.AUDIT_ONLY
            assert conn.execute(routing_events_table.update().values(reason_ref=None)).rowcount == 1
    claimed = harness.factory.scheduler.claim_pending_sink(
        coordination_token=harness.leader,
        lease_owner=harness.leader.worker_id,
        lease_seconds=60,
        sink_ids={"bad": "sink_bad"},
        edge_ids={("source", "__quarantine__"): harness.edge_id},
    )
    assert claimed is not None and claimed.token_id == result.token.token_id


_GATE = """
gates:
  - name: required_field_gate
    input: processing
    condition: "row['missing'] > 0"
    routes:
      'true': output
      'false': output
    on_error: errors
"""
_EXPANSION = (
    _UNBOUND_YAML.replace("on_error: discard", "on_error: errors")
    + """
  errors:
    plugin: json
    on_write_failure: discard
    options:
      path: "{output_path}.errors"
      format: jsonl
      schema: {{mode: observed}}
"""
)


@pytest.fixture(params=["gate", "expansion"])
def parked_failure(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[LandscapeDB, TokenWorkItem]]:
    """Keep the original handoff before terminalization scrubs the row payload."""
    parked: list[TokenWorkItem] = []
    original = TokenSchedulerRepository.mark_pending_sink

    def remember(scheduler: TokenSchedulerRepository, **kwargs: Any) -> TokenWorkItem:
        item = original(scheduler, **kwargs)
        if item.pending_sink_name == "errors":
            parked.append(item)
        return item

    monkeypatch.setattr(TokenSchedulerRepository, "mark_pending_sink", remember)
    if request.param == "gate":
        db = _run_pipeline(tmp_path, processing_yaml=_GATE).db
    else:
        path, _, _ = _build_and_run(tmp_path, _EXPANSION)
        db = LandscapeDB(f"sqlite:///{path}")
    try:
        (item,) = parked
        yield db, item
    finally:
        db.close()


def test_parked_failure_proves_producer_and_destination(parked_failure: tuple[LandscapeDB, TokenWorkItem]) -> None:
    from elspeth.core.landscape.scheduler.pending_routing import validate_pending_routes

    db, item = parked_failure
    with db.write_connection() as conn:
        edge = conn.execute(select(edges_table).where(edges_table.c.default_mode == RoutingMode.DIVERT)).one()
        sinks = {"errors": edge.to_node_id}
        edges = {(edge.from_node_id, edge.label): edge.edge_id}
        validate_pending_routes(conn, [item], {}, sinks, edges)
        with pytest.raises(AuditIntegrityError):
            validate_pending_routes(conn, [item], {}, {"errors": "other-sink"}, edges)
        with pytest.raises(AuditIntegrityError):
            validate_pending_routes(conn, [item], {}, sinks, {(edge.from_node_id, edge.label): "other-edge"})
        with pytest.raises(AuditIntegrityError):
            validate_pending_routes(conn, [replace(item, token_id="other-token")], {}, sinks, edges)
        if edge.label == "__error_required_field_gate__":
            with pytest.raises(AuditIntegrityError):
                validate_pending_routes(conn, [replace(item, pending_error_message="different")], {}, sinks, edges)
            for change in ({"reason_ref": None}, {"reason_ref": "e" * 64, "reason_hash": "e" * 64}):
                savepoint = conn.begin_nested()
                statement = routing_events_table.update().where(routing_events_table.c.edge_id == edge.edge_id).values(change)
                assert conn.execute(statement).rowcount == 1
                with pytest.raises(AuditIntegrityError):
                    validate_pending_routes(conn, [item], {}, sinks, edges)
                savepoint.rollback()
        state = (node_states_table.c.node_id == edge.from_node_id) & (node_states_table.c.token_id == item.token_id)
        assert conn.execute(node_states_table.update().where(state).values(input_hash="f" * 64)).rowcount == 1
        with pytest.raises(AuditIntegrityError):
            validate_pending_routes(conn, [item], {}, sinks, edges)
