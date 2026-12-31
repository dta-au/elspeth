"""Sink evidence keeps exact row and remote object identities."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from elspeth.contracts import RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.sink_effects import RestrictedSinkEffectContext, SinkEffectInspectionRequest
from elspeth.core.config import GateSettings
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.query_repository import QueryRepository
from elspeth.core.landscape.scheduler.payload_codec import deserialize_row_payload, serialize_row_payload
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.sinks._remote_object_effects import RemoteObjectPreconditionError
from elspeth.plugins.sinks.aws_s3_sink import AWSS3Sink, _S3Client
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSink
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.transforms.reference_join import ReferenceJoin
from tests.fixtures.base_classes import as_sink, as_source, as_transform, inject_write_failure
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink


@pytest.mark.parametrize("divergent", [False, True], ids=["matching", "changed-instant"])
def test_gate_retention_binds_typed_join_default(
    tmp_path: Path, payload_store: PayloadStore, monkeypatch: pytest.MonkeyPatch, divergent: bool
) -> None:
    data = tmp_path / "source.jsonl"
    data.write_text('{"sku":"missing","accepted":false}\n', encoding="utf-8")
    source = JSONSource(
        {"path": str(data), "schema": {"mode": "fixed", "fields": ["sku: str", "accepted: bool"]}, "on_validation_failure": "discard"}
    )
    instant = datetime.fromisoformat("2026-12-21T08:30:00+05:30")
    join = ReferenceJoin(
        {
            "schema": {"mode": "observed"},
            "reference_content": "sku,start\nknown,later\n",
            "reference_format": "csv",
            "key_field": "sku",
            "reference_key_name": "sku",
            "output": {"starts_at": "ref['start']"},
            "on_miss": "default",
            "default_values": {"starts_at": instant},
        }
    )
    join.on_error = "discard"
    target = tmp_path / "retained.csv"
    retained = inject_write_failure(
        CSVSink(
            {
                "path": str(target),
                "schema": {"mode": "observed"},
                "require_all_rows": True,
                "include_audit_context": True,
                "include_disposition_reason": True,
            }
        ),
        "discard",
    )
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(join)],
        gates=[
            GateSettings(
                name="quality",
                input="checked",
                condition="row['accepted']",
                on_error="discard",
                routes={"true": "default", "false": "retained"},
            )
        ],
        sinks={"default": as_sink(CollectSink("default")), "retained": as_sink(retained)},
    )
    query = QueryRepository.get_sink_error_handoffs
    restored: list[datetime] = []

    def handoffs(self: QueryRepository, *, run_id: str, token_id: str, row_id: str) -> tuple[TokenWorkItem, ...]:
        items = query(self, run_id=run_id, token_id=token_id, row_id=row_id)
        (item,) = items
        if item.status is TokenWorkStatus.TERMINAL:
            return items
        row = deserialize_row_payload(item.row_payload_json)
        values = row.to_dict()
        assert isinstance(values["starts_at"], datetime)
        restored.append(values["starts_at"])
        if not divergent:
            return items
        values["starts_at"] += timedelta(seconds=1)
        changed = serialize_row_payload(PipelineRow(values, row.contract))
        return (replace(item, row_payload_json=changed),)

    monkeypatch.setattr(QueryRepository, "get_sink_error_handoffs", handoffs)
    graph = build_production_graph(config)
    with make_landscape_db() as db:
        if divergent:
            with pytest.raises(LandscapeRecordError, match="handoff carries a different row"):
                Orchestrator(db).run(config, graph=graph, payload_store=payload_store)
            assert not target.exists()
        else:
            result = Orchestrator(db).run(config, graph=graph, payload_store=payload_store)
            assert result.status is RunStatus.COMPLETED
            with target.open(encoding="utf-8", newline="") as stream:
                (record,) = csv.DictReader(stream)
            assert json.loads(record["row_json"]) == {"sku": "missing", "accepted": False, "starts_at": "2026-12-21T03:00:00+00:00"}
            assert record["outcome"] == TerminalOutcome.SUCCESS.value
            assert record["path"] == TerminalPath.GATE_ROUTED.value
            assert record["error_hash"] == ""
            assert record["disposition_reason"] == "Gate quality selected false and routed this row to retained."
    assert restored and all(value == instant for value in restored)


@pytest.mark.parametrize("provider", ["s3", "azure"])
@pytest.mark.parametrize("size", [2**53 - 1, 2**53], ids=["largest-exact", "outside-canonical-range"])
def test_inspection_rejects_unrepresentable_remote_size(provider: str, size: int) -> None:
    """A malformed SDK response must fail as a precondition before evidence construction."""
    sink: AWSS3Sink | AzureBlobSink
    if provider == "s3":
        sink = AWSS3Sink({"bucket": "bucket", "key": "out.json", "format": "json", "schema": {"mode": "observed"}})
        client = Mock(spec_set=_S3Client)
        client.head_object.return_value = {"ContentLength": size, "ETag": '"etag-1"'}
        sink._s3_client = client
    else:
        sink = AzureBlobSink(
            {
                "account_url": "https://example.blob.core.windows.net",
                "use_managed_identity": True,
                "container": "container",
                "blob_path": "out.json",
                "format": "json",
                "schema": {"mode": "observed"},
            }
        )
        client = Mock(spec_set=["account_name", "get_blob_client"], account_name="example")
        blob = Mock(spec_set=["get_blob_properties"])
        client.get_blob_client.return_value = blob
        blob.get_blob_properties.return_value = SimpleNamespace(
            size=size, etag='"etag-1"', metadata={}, content_settings=SimpleNamespace(content_md5=None)
        )
        sink._container_client = client

    request = SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None)
    context = RestrictedSinkEffectContext(
        run_id="run", run_started_at=datetime(2026, 12, 21, tzinfo=UTC), operation_id="operation", sink_node_id="sink"
    )
    if size == 2**53:
        with pytest.raises(RemoteObjectPreconditionError, match=r"ContentLength|size"):
            sink.inspect_effect(request, context)
    else:
        evidence = sink.inspect_effect(request, context).evidence
        assert type(evidence["observed_size"]) is int
        assert evidence["observed_size"] == size
        assert evidence["observed_etag"] == '"etag-1"'
