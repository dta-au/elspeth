"""A step can read any payload its run may use, in the first process and after a resume."""

from __future__ import annotations

import csv
import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.schema import payload_uses_table, token_work_items_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from tests.integration.engine.test_follower_retry_and_reclaim import _ready_site
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline
from tests.integration.pipeline.test_csv_disposition_reason import _assert_retained_evidence


def _fan_out(root: Path) -> PayloadPipeline:
    """One source row becomes several queued rows, each with its own registered payload."""
    pipeline = PayloadPipeline.create(root)
    digests = [pipeline.register(f"text {name}\n".encode()) for name in ("a", "b", "c")]
    pipeline.source_rows({"name": "first", "refs": digests})
    pipeline.transform("explode", "json_explode", source="rows", on_success="blobs", array_field="refs", output_field="blob_ref")
    pipeline.transform("expand", "blob_text_expand", source="blobs", on_success="out", include_index=False)
    return pipeline


@pytest.mark.parametrize("on_call", [1, 2])
def test_resumed_leader_reads_every_queued_blob_like_the_first_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_call: int
) -> None:
    retrieved: list[str] = []
    retrieve = PluginPayloadStore.retrieve_bounded

    def observe_read(store: PluginPayloadStore, content_hash: str, *, max_bytes: int) -> bytes | None:
        body = retrieve(store, content_hash, max_bytes=max_bytes)
        assert body is not None and sha256(body).hexdigest() == content_hash
        retrieved.append(content_hash)
        return body

    monkeypatch.setattr(PluginPayloadStore, "retrieve_bounded", observe_read)
    expected = {sha256(f"text {name}\n".encode()).hexdigest() for name in "abc"}
    whole = _fan_out(tmp_path / "whole")
    result = whole.run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert sorted(retrieved) == sorted(expected)
    assert [row["line"] for row in whole.rows()] == ["text a", "text b", "text c"]

    retrieved.clear()
    stopped = _fan_out(tmp_path / "stopped")
    run_id = stopped.crash_in(monkeypatch, BlobTextExpand, on_call=on_call)
    # Siblings can tie on creation time and be claimed in work-item ID order.
    assert len(retrieved) == on_call - 1
    assert set(retrieved) <= expected
    pending = expected.difference(retrieved)
    with stopped.database() as db, db.read_only_connection() as conn:
        table = token_work_items_table
        queued = [
            item_from_mapping(r)
            for r in conn.execute(select(table).where(table.c.run_id == run_id, table.c.status.in_(("ready", "leased")))).mappings()
        ]
    assert queued
    uses = stopped.uses()
    assert {
        digest for item in queued for _, _, _, _, site, digest in uses if item.node_id and site == _ready_site(item, item.node_id)
    } == pending
    retrieved.clear()
    with patch.object(files, "read", wraps=files.read) as reads:
        result = stopped.resume(run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    assert sorted(retrieved) == sorted(pending)
    assert pending <= {call.args[1] for call in reads.call_args_list}
    assert sorted(row["line"] for row in stopped.rows()) == ["text a", "text b", "text c"]
    assert stopped.outcomes() == whole.outcomes()


def test_missing_sibling_site_stops_resume_before_consumption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = _fan_out(tmp_path)
    run_id = pipeline.crash_in(monkeypatch, BlobTextExpand)
    digest = sha256(b"text c\n").hexdigest()
    with pipeline.database() as db, db.write_connection() as conn:
        queue = token_work_items_table
        pending = conn.execute(select(queue).where(queue.c.run_id == run_id, queue.c.status.in_(("ready", "leased")))).mappings()
        sites = [_ready_site(item, item.node_id) for row in pending if (item := item_from_mapping(row)).node_id]
        u = payload_uses_table
        sibling = u.c.owner_kind == "RUN", u.c.owner_id == run_id, u.c.purpose == "CONTENT", u.c.digest == digest
        site = conn.execute(select(u.c.site).where(*sibling, u.c.site.in_(sites))).scalar_one()
        restore = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='trg_payload_uses_delete'").scalar_one()
        conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_delete")
        assert conn.execute(u.delete().where(*sibling, u.c.site == site)).rowcount == 1
        conn.exec_driver_sql(restore)
    assert pipeline.resume(run_id).exit_code != 0
    assert not any(row["line"] == "text c" for row in pipeline.rows())


@pytest.mark.parametrize("stop", [False, True])
def test_sink_reads_the_routing_reason_that_a_gate_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool) -> None:
    """The gate's claimed item published the reason. The sink's leader, or a resumed one, must verify it."""
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "retained"))
    pipeline.source_rows({"name": "a", "ok": True}, {"name": "b", "ok": False})
    pipeline.config["gates"] = [
        {"name": "check", "input": "rows", "condition": "row['ok']", "on_error": "discard", "routes": {"true": "out", "false": "retained"}}
    ]
    pipeline.config["sinks"]["retained"] = {
        "plugin": "csv",
        "on_write_failure": "discard",
        "options": {
            "path": str(tmp_path / "retained.csv"),
            "require_all_rows": True,
            "include_audit_context": True,
            "include_disposition_reason": True,
            **OBSERVED,
        },
    }
    result = pipeline.resume(pipeline.crash_in(monkeypatch, SinkEffectCoordinator, method="_fault", on_call=1)) if stop else pipeline.run()
    assert result.exit_code == 0, (result.output, result.exception)
    with (tmp_path / "retained.csv").open(newline="") as stream:
        (record,) = csv.DictReader(stream)
    with pipeline.database() as db:
        _assert_retained_evidence(db, pipeline.run_id(), record, "row['ok']")
    assert json.loads(record["row_json"])["name"] == "b"
    assert record["disposition_reason"] == "Gate check selected false and routed this row to retained."
