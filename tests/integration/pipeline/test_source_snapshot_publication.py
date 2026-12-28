"""Finite source iteration must register the child before publishing operation metadata."""

from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.operation_payloads import hold_operation_input
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import operations_table, payload_uses_table, rows_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, source_iteration
from elspeth.engine.orchestrator.source_snapshot import encode_source_snapshot, load_committed_source_snapshot
from elspeth.plugins.sources.blob_rows import BlobRowsSource
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import _leader, _source, source_snapshot


class _StopAtSnapshot(Exception):
    """Stop after observing the source boundary, before row processing."""


@pytest.mark.parametrize("fail_child", [True, False])
def test_live_snapshot_child_precedes_metadata_and_first_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_child: bool) -> None:
    path = tmp_path / "in.jsonl"
    path.write_text('{"id":1}\n')
    source = JSONSource(
        {
            "path": str(path),
            "snapshot_for_resume": True,
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }
    )
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"output": as_sink(CollectSink("output"))})
    graph = build_production_graph(config)
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'db'}") as db:
        stage = RunPayloadContext.stage(db, root=tmp_path / "payloads", run_id="snapshot")
        seen: list[tuple[str, str]] = []
        original = RunPayloadStore.store
        op = operations_table.c

        def store(self: RunPayloadStore, content: bytes) -> str:
            require_no_active_transaction(db.engine)
            if content.startswith(b'{"version": 3, "source_name":'):
                with db.read_only_connection() as conn:
                    status = conn.execute(select(op.status).where(op.operation_type == "source_load")).scalar_one()
                seen.append((status, sha256(content).hexdigest()))
                if fail_child:
                    raise _StopAtSnapshot("child refused")
            return original(self, content)

        def before_rows(content: bytes, *, source_name: str) -> None:
            assert seen == [("open", sha256(content).hexdigest())]
            raise _StopAtSnapshot("metadata committed")

        monkeypatch.setattr(RunPayloadStore, "store", store)
        monkeypatch.setattr(source_iteration, "decode_source_snapshot", before_rows)
        with pytest.raises(_StopAtSnapshot, match="child refused" if fail_child else "metadata committed"):
            Orchestrator(db).run(config, graph=graph, payload_store=stage.store, payload_context=stage)
        assert len(seen) == 1 and seen[0][0] == "open"
        with db.read_only_connection() as conn:
            assert conn.scalar(select(rows_table.c.row_id)) is None
            row = conn.execute(select(operations_table).where(op.operation_type == "source_load")).one()
            assert row.input_data_ref == row.input_data_hash == stable_hash({"source_plugin": "json", "snapshot_for_resume": True})
            prefix = stable_hash((row.run_id, "operations", row.operation_id))
            expected = {(prefix + stable_hash("input_data_ref"), row.input_data_hash)}
            if fail_child:
                assert (row.status, row.output_data_ref) == ("failed", None)
            else:
                metadata = stable_hash({"source_snapshot_version": 3, "source_snapshot_ref": seen[0][1]})
                assert row.status == "completed" and row.output_data_ref == row.output_data_hash == metadata
                expected.update(
                    {(prefix + stable_hash("output_data_ref"), metadata), (prefix + stable_hash("source_snapshot_ref"), seen[0][1])}
                )
            u = payload_uses_table.c
            assert set(conn.execute(select(u.site, u.digest).where(u.site.startswith(prefix)))) == expected


@pytest.mark.parametrize("missing", ["input_data_ref", "output_data_ref", "source_snapshot_ref"])
def test_snapshot_recovery_requires_each_original_operation_site(tmp_path: Path, missing: str) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        store, token = _leader(db, tmp_path)
        _source(store)
        operation, _ = source_snapshot(store, encode_source_snapshot([], source_name="primary", max_bytes=1024))
        reader = RunPayloadStore.resume(db, binding=store.binding, token=token)
        factory = RecorderFactory(db, payload_store=reader)
        input_ref = stable_hash({"source_plugin": "csv", "snapshot_for_resume": True})

        def recover() -> None:
            hold_operation_input(reader, operation_id=operation, ref=input_ref)
            stream = load_committed_source_snapshot(factory, reader, run_id=store.run_id, source_id="source", source_name="primary")
            assert stream.rows == () and stream.stop is None

        recover()
        site = stable_hash((store.run_id, "operations", operation)) + stable_hash(missing)
        with db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_delete")
            assert conn.execute(payload_uses_table.delete().where(payload_uses_table.c.site == site)).rowcount == 1
        with pytest.raises(AuditIntegrityError, match="site"):
            recover()


def test_local_blob_source_adopts_all_descriptors_before_its_first_existence_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "payloads"
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        producer = active_run_payload(db, root, "producer")
        refs = [producer.store(bytes([i])) for i in range(6)]
        blobs = [
            {
                "blob_id": f"00000000-0000-4000-a000-{index:012d}",
                "payload_ref": ref,
                "filename": f"image-{index}.png",
                "mime_type": "image/png",
                "size_bytes": 1,
            }
            for index, ref in enumerate(refs)
        ]
        source = BlobRowsSource({"blobs": blobs, "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
        sink = CollectSink("out")
        config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"output": as_sink(sink)})
        graph = build_production_graph(config)
        checked: list[str] = []
        exists = PluginPayloadStore.exists

        def inspect(self: PluginPayloadStore, content_hash: str) -> bool:
            if not checked:
                with db.read_only_connection() as conn:
                    op = conn.execute(select(operations_table).where(operations_table.c.operation_type == "source_load")).one()
                    assert op.status == "open"
                    assert conn.scalar(select(rows_table.c.row_id)) is None
                    prefix = stable_hash((op.run_id, "operations", op.operation_id))
                    u = payload_uses_table.c
                    assert op.input_data_ref == op.input_data_hash == stable_hash({"source_plugin": "blob_rows"})
                    assert set(conn.execute(select(u.site, u.digest).where(u.site.startswith(prefix)))) == {
                        (
                            prefix + stable_hash(canonical_json(["source", op.node_id, "blobs.payload_ref", index])),
                            ref,
                        )
                        for index, ref in enumerate(refs)
                    } | {(prefix + stable_hash("input_data_ref"), op.input_data_hash)}
            checked.append(content_hash)
            return exists(self, content_hash)

        monkeypatch.setattr(PluginPayloadStore, "exists", inspect)
        Orchestrator(db).run(config, graph=graph, payload_store=FilesystemPayloadStore(root))
        assert checked == refs
        assert [row["blob_ref"] for row in sink.results] == refs
