"""Finite source iteration must seal the child before publishing operation metadata."""

from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_dependencies import DependencyKind, PayloadDependency
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadEdgeRole, operations_table, payload_edges_table, rows_table
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, source_iteration
from elspeth.plugins.sources.blob_rows import BlobRowsSource
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.fixtures.run_payload_admission import active_run_payload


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
            if content.startswith(b'{"version": 1, "source_name":'):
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
            status, metadata = conn.execute(select(op.status, op.output_data_ref).where(op.operation_type == "source_load")).one()
            edge = payload_edges_table.c
            if fail_child:
                assert (status, metadata) == ("failed", None)
                assert conn.scalar(select(edge.role)) is None
            else:
                assert status == "completed" and metadata is not None
                assert conn.execute(select(edge.role, edge.left_sha256, edge.right_sha256)).one() == (
                    PayloadEdgeRole.SNAPSHOT_CHILD,
                    metadata,
                    seen[0][1],
                )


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
        exists = RunPayloadStore.exists

        def inspect(self: RunPayloadStore, content_hash: str) -> bool:
            if not checked:
                with db.read_only_connection() as conn:
                    op = conn.execute(select(operations_table).where(operations_table.c.operation_type == "source_load")).one()
                    assert op.status == "open"
                    assert conn.scalar(select(rows_table.c.row_id)) is None
                    actual = conn.execute(
                        select(fields.c.field_name, fields.c.sha256, fields.c.critical)
                        .join_from(fields, publications, fields.c.publication_id == publications.c.publication_id)
                        .where(
                            publications.c.owner_table == "operations",
                            publications.c.owner_key == op.operation_id,
                            publications.c.operation_id == f"begin:{op.operation_id}",
                            fields.c.field_name != "input_data_ref",
                        )
                    )
                    assert set(actual) == {
                        (PayloadDependency(ref, op.node_id, "blobs.payload_ref", DependencyKind.SOURCE, index).location, ref, True)
                        for index, ref in enumerate(refs)
                    }
            checked.append(content_hash)
            return exists(self, content_hash)

        monkeypatch.setattr(RunPayloadStore, "exists", inspect)
        Orchestrator(db).run(config, graph=graph, payload_store=FilesystemPayloadStore(root))
        assert checked == refs
        assert [row["blob_ref"] for row in sink.results] == refs
