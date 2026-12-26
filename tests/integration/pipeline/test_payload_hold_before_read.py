"""A step can read any payload its run may use, in the first process and after a resume."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline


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
    whole = _fan_out(tmp_path / "whole")
    result = whole.run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert [row["line"] for row in whole.rows()] == ["text a", "text b", "text c"]

    stopped = _fan_out(tmp_path / "stopped")
    run_id = stopped.crash_in(monkeypatch, BlobTextExpand, on_call=on_call)
    result = stopped.resume(run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    assert sorted(row["line"] for row in stopped.rows()) == ["text a", "text b", "text c"]
    assert stopped.outcomes() == whole.outcomes()


@pytest.mark.parametrize("stop", [False, True])
def test_sink_reads_the_routing_reason_that_a_gate_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool) -> None:
    """The gate's claimed item published the reason. The sink's leader, or a resumed one, must hold it."""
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
    assert json.loads(record["row_json"])["name"] == "b"
    assert record["disposition_reason"] == "Gate check selected false and routed this row to retained."
