"""Replay derives read roles from the actual graph, including disjoint routes."""

from types import SimpleNamespace

from elspeth.contracts.enums import NodeType
from elspeth.contracts.row_data import RowDataResult, RowDataState
from elspeth.core.canonical import canonical_json
from elspeth.core.dag import ExecutionGraph
from elspeth.core.replay_payload_store import collect_source_payload_refs
from tests.unit.core.test_replay_local_io import _MemoryStore


def test_replay_blob_fields_include_textract_llm_images_and_web_multipart() -> None:
    graph = ExecutionGraph()
    store = _MemoryStore()
    document = store.store(b"document")
    photo = store.store(b"photo")
    upload = store.store(b"upload")
    ordinary = store.store(b"ordinary")
    parts = [{"name": "file", "filename": "query.txt", "blob_ref": upload, "content_type": "text/plain"}]
    rows = {
        "document": {"candidate": document, "photos": [ordinary]},
        "images": {"photos": [photo], "candidate": ordinary},
        "upload": {"candidate": parts},
        "text": {"candidate": ordinary},
    }
    for source, plugin, config in (
        ("document", "aws_textract_inline_analysis", {"blob_ref_field": "candidate"}),
        ("images", "llm", {"image_inputs": [{"field": "photos", "format": "png"}]}),
        ("upload", "web_scrape", {"request_multipart_field": "candidate"}),
        ("text", "blob_json_expand", {"source": "field", "blob_ref_field": "candidate"}),
    ):
        graph.add_node(source, node_type=NodeType.SOURCE, plugin_name="csv")
        graph.add_node(plugin, node_type=NodeType.TRANSFORM, plugin_name=plugin, config=config)
        graph.add_edge(source, plugin, label="continue")
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _: [
                [
                    SimpleNamespace(
                        row_id=key, source_node_id=key, source_row_index=0, source_data_ref=store.store(canonical_json(data).encode())
                    )
                    for key, data in rows.items()
                ]
            ],
            get_row_data=lambda key: RowDataResult(state=RowDataState.AVAILABLE, data=rows[key]),
            get_all_tokens_for_run=lambda _: [],
            get_all_node_states_for_run=lambda _: [],
            get_all_calls_for_run=lambda _: [],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _: []),
    )
    refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert refs.input_refs == {document, photo, upload}
    assert set(store.reads) == {document, photo}
    assert ordinary not in refs.input_refs
    assert not refs.output_refs

    # Only the admitting source changes. The same scalar is now a real read.
    rows["document"]["candidate"] = ordinary
    refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert refs.input_refs == {ordinary, photo, upload}
    assert ordinary in store.reads
