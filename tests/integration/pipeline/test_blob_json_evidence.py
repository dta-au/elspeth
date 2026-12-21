"""Blob JSON diagnostic samples must survive the real routed-error writer."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import token_work_items_table, transform_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.plugins.transforms.blob_json_expand import BlobJSONExpand
from tests.fixtures.landscape import make_landscape_db
from tests.integration.pipeline.test_batch_flush_recovery_and_redaction import _crash_sequence, _resume
from tests.integration.pipeline.test_batch_reason_non_canonical import _observe_replay
from tests.integration.pipeline.test_row_type_violation_routing import _build_pipeline


def test_missing_field_preserves_available_sample_and_routes_original_document(tmp_path: Path) -> None:
    keys = [f"key_{i:04d}" for i in range(515)]
    row = {"content": json.dumps([dict.fromkeys(reversed(keys), "value")])}
    plugin = BlobJSONExpand({"schema": {"mode": "observed"}, "source": "field", "format": "json", "fields": ["required"]})
    sinks, graph, settings, config = _build_pipeline(plugin, row, on_error="quarantine")
    db = make_landscape_db()
    run = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    assert run.rows_failed == 1
    assert sinks["quarantine"].results == [row]
    with db.engine.connect() as conn:
        details = conn.execute(
            select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == run.run_id)
        ).scalar_one()
    reason = json.loads(details)
    assert reason["reason"] == "missing_field"
    assert reason["fields"] == ["required"]
    assert reason["available_fields"] == keys[:512]
    assert reason["available_fields_count"] == 515
    assert reason["available_fields_omitted"] == 3


@pytest.mark.parametrize("count", [512, 513])
@pytest.mark.parametrize("cause", ["missing_field", "field_collision"])
def test_complete_declared_fields_survive_pending_sink_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, cause: str
) -> None:
    # Header-spelled inline input cannot promise normalized forwarding. Its
    # actual row keys therefore reach the plugin's own collision check.
    text_field = "Body" if cause == "field_collision" else "content"
    row = {text_field: '[{"present": 1}]'}
    if cause == "field_collision":
        fields = [f"required_{i:04d}" for i in reversed(range(count - 1))]
        expected = sorted([*fields, "json_record_index"])
        row.update(dict.fromkeys(expected, "existing"))
    else:
        fields = [f"required_{i:04d}" for i in reversed(range(count))]
        expected = fields
    plugin = BlobJSONExpand(
        {"schema": {"mode": "observed"}, "source": "field", "text_field": text_field, "format": "json", "fields": ["present", *fields]}
    )
    assert plugin.declared_input_fields == frozenset({text_field})
    sinks, graph, settings, config = _build_pipeline(plugin, row, on_error="quarantine")
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    store = FilesystemPayloadStore(tmp_path / "payloads")
    checkpoints = CheckpointManager(db)
    orchestrator = Orchestrator(
        db=db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    _crash_sequence([(SinkFlushCoordinator, "flush_and_write_sinks", SinkFlushCoordinator.flush_and_write_sinks, False)], 1, monkeypatch)
    with pytest.raises(RuntimeError, match="injected crash"):
        orchestrator.run(config, graph=graph, settings=settings, payload_store=store)
    assert sinks["quarantine"].results == []
    work, errors = token_work_items_table.c, transform_errors_table.c
    with db.connection() as conn:
        run_id, token_id, message, digest, details = conn.execute(
            select(work.run_id, work.token_id, work.pending_error_message, work.pending_error_hash, errors.error_details_json)
            .join(transform_errors_table, work.token_id == errors.token_id)
            .where(work.status == "pending_sink")
        ).one()
    assert message == details
    assert digest == sha256(details.encode()).hexdigest()[:16]
    replayed = _observe_replay(monkeypatch)
    result = _resume(
        {
            "db": db,
            "checkpoint_mgr": checkpoints,
            "graph": graph,
            "config": config,
            "payload_store": store,
            "orchestrator": orchestrator,
        },
        run_id,
    )
    assert result.run_id == run_id and replayed == [token_id]
    assert sinks["quarantine"].results == [row]
    with db.connection() as conn:
        assert conn.execute(select(errors.error_details_json).where(errors.run_id == run_id)).scalar_one() == details
    reason = json.loads(details)
    assert reason["reason"] == cause
    assert reason["fields"] == expected
