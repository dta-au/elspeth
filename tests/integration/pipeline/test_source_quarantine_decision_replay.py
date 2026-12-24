"""Replay checks the full DIVERT decision from a completed source quarantine."""

import json
from pathlib import Path

import pytest
from sqlalchemy import delete, insert, select, update

from elspeth.contracts.enums import RoutingMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import edges_table, routing_events_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.source_replay import prepare_audited_sources
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.orchestrator.test_quarantine_routing import QuarantineSource


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("delete", "source quarantine DIVERT decision missing"),
        ("duplicate", "source quarantine DIVERT decision missing"),
        ("ordinal", "source quarantine DIVERT decision missing"),
        ("mode", "source quarantine DIVERT decision missing"),
        ("edge", "source quarantine DIVERT edge differs"),
        ("hash", "quarantine reason reference missing or inconsistent"),
        ("non-dict", "malformed quarantine reason"),
        ("empty-substitutions", "replay cannot reproduce a row whose values were replaced for storage"),
        ("extra-key", "quarantine reason disagrees with the canonical ordinary reason"),
        ("error", "quarantine reason disagrees with failed state"),
        ("no-store", "quarantine reason reference missing or inconsistent"),
        ("stored-substitutions", "replay cannot reproduce a row whose values were replaced for storage"),
    ],
)
def test_replay_refuses_incomplete_source_quarantine_decision(tmp_path: Path, change: str, message: str) -> None:
    row = {"value": {1} if change == "stored-substitutions" else "bad"}
    source = QuarantineSource([], [(row, "bad value")])
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[],
        sinks={"default": as_sink(CollectSink("default")), "quarantine": as_sink(CollectSink("quarantine"))},
    )
    store = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=store)
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        assert run.rows_quarantined == 1
        reader = RecorderFactory.read_only(db, payload_store=store)
        if change != "stored-substitutions":
            (original,) = prepare_audited_sources(reader, run.run_id, config.sources)["primary"].rows
            assert original.quarantine_error == "bad value"

        with db.write_connection() as conn:
            events = routing_events_table
            event = conn.execute(select(events).where(events.c.run_id == run.run_id)).mappings().one()
            event_id = events.c.event_id == event["event_id"]
            if change == "delete":
                conn.execute(delete(events).where(event_id))
            elif change == "duplicate":
                conn.execute(insert(events).values({**event, "event_id": "second-event", "routing_group_id": "second-group"}))
            elif change == "ordinal":
                conn.execute(update(events).where(event_id).values(ordinal=1))
            elif change == "mode":
                conn.execute(update(events).where(event_id).values(mode=RoutingMode.MOVE.value))
            elif change == "edge":
                conn.execute(update(edges_table).where(edges_table.c.edge_id == event["edge_id"]).values(label="other"))
            elif change == "hash":
                conn.execute(update(events).where(event_id).values(reason_hash="0" * 64))
            elif change == "no-store":
                # Row payload lookup retains its store. Remove reason retrieval alone.
                reader.payload_store = None
            elif change == "stored-substitutions":
                # Use the source's actual stored record for this case.
                (record,) = json.loads(store.retrieve(event["reason_ref"]))["substitutions"]
                assert (record["type"], record["path"]) == ("builtins.set", "/value")
            else:
                reason = {
                    "non-dict": [],
                    "empty-substitutions": {"quarantine_error": "bad value", "substitutions": []},
                    "extra-key": {"quarantine_error": "bad value", "extra": True},
                    "error": {"quarantine_error": "different error"},
                }[change]
                ref = store.store(canonical_json(reason).encode("utf-8"))
                conn.execute(update(events).where(event_id).values(reason_hash=ref, reason_ref=ref))
        with pytest.raises(AuditIntegrityError, match=message):
            prepare_audited_sources(reader, run.run_id, config.sources)
