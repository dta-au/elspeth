"""Replay local IO uses retained, bound evidence before current files or blobs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from elspeth.config_loading import load_settings
from elspeth.contracts.audit import Call, NodeStateCompleted, NodeStateFailed
from elspeth.contracts.enums import CallEffect, CallStatus, CallType, NodeStateStatus, NodeType, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_dependencies import DependencyFailure
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.contracts.row_data import CallDataResult, CallDataState, RowDataResult, RowDataState
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.config import resolve_config
from elspeth.core.dag import ExecutionGraph
from elspeth.core.payload_ledger.rejections import RefusedReference
from elspeth.core.replay_payload_store import SourceBoundPayloadStore, SourceRefusals, collect_source_payload_refs
from elspeth.core.template_materialization import TemplateFileError, TemplateOptionMaterializer
from elspeth.plugins.transforms.blob_csv_expand import BlobCSVExpand
from elspeth.plugins.transforms.blob_json_expand import BlobJSONExpand
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from elspeth.plugins.transforms.pdf_rasterize import PDFRasterize
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context


class _MemoryStore:
    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.blobs = {} if blobs is None else dict(blobs)
        self.reads: list[str] = []

    def retrieve(self, content_hash: str) -> bytes:
        self.reads.append(content_hash)
        return self.blobs[content_hash]

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        self.reads.append(content_hash)
        content = self.blobs[content_hash]
        return content if len(content) <= max_bytes else None

    def store(self, content: bytes) -> str:
        content_hash = hashlib.sha256(content).hexdigest()
        self.blobs[content_hash] = content
        return content_hash

    def exists(self, content_hash: str) -> bool:
        return content_hash in self.blobs


def test_replay_file_option_uses_archived_content_without_live_file(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.yaml"
    options = {"reference_file": "missing.csv"}
    archived = {"reference_source": "missing.csv", "reference_content": "sku,value\nA,old\n"}
    materializer = TemplateOptionMaterializer(settings_path)

    assert materializer.materialize_options(options, run_mode=RunMode.REPLAY, source_options=archived) == {
        "reference_source": "missing.csv",
        "reference_content": "sku,value\nA,old\n",
    }
    with pytest.raises(TemplateFileError, match="no matching materialized content"):
        materializer.materialize_options(options, run_mode=RunMode.REPLAY, source_options=None)


def test_verify_file_option_detects_changed_content(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.yaml"
    reference = tmp_path / "reference.csv"
    reference.write_text("sku,value\nA,current\n", encoding="utf-8")
    archived = {"reference_source": "reference.csv", "reference_content": "sku,value\nA,old\n"}
    materializer = TemplateOptionMaterializer(settings_path)

    with pytest.raises(TemplateFileError, match="differs from source-run"):
        materializer.materialize_options({"reference_file": "reference.csv"}, run_mode=RunMode.VERIFY, source_options=archived)
    reference.write_text(archived["reference_content"], encoding="utf-8")
    assert (
        materializer.materialize_options({"reference_file": "reference.csv"}, run_mode=RunMode.VERIFY, source_options=archived)[
            "reference_content"
        ]
        == archived["reference_content"]
    )


def test_replay_file_option_binds_unnamed_plugin(tmp_path: Path) -> None:
    materializer = TemplateOptionMaterializer(tmp_path / "settings.yaml")
    config = {"transforms": [{"plugin": "reference_join", "options": {"reference_file": "missing.csv"}}]}
    source_settings = {
        "transforms": [
            {
                "plugin": "reference_join",
                "options": {"reference_source": "missing.csv", "reference_content": "sku,value\nA,archived\n"},
            }
        ]
    }

    materialized = materializer.materialize_config(config, run_mode=RunMode.REPLAY, source_settings=source_settings)
    assert materialized["transforms"][0]["options"]["reference_content"] == "sku,value\nA,archived\n"


def test_load_settings_replay_binds_reference_file_before_read(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    example = repo_root / "examples/reference_join"
    raw = yaml.safe_load((example / "settings.yaml").read_text(encoding="utf-8"))
    settings_path = tmp_path / "settings.yaml"
    reference_path = tmp_path / "products.csv"
    reference_path.write_bytes((example / "products.csv").read_bytes())
    settings_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    source_settings = resolve_config(load_settings(settings_path))
    reference_path.unlink()
    raw["run_mode"] = "replay"
    raw["replay_from"] = "source-run"
    settings_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(TemplateFileError, match="no matching materialized content"):
        load_settings(settings_path)
    replay = load_settings(settings_path, source_settings=source_settings)
    assert replay.transforms[0].options["reference_content"] == source_settings["transforms"][0]["options"]["reference_content"]


def test_replay_payload_reads_only_source_run_evidence_and_restores_archived_output() -> None:
    input_bytes = b"source row blob"
    output_bytes = b"archived rendered page"
    input_hash = hashlib.sha256(input_bytes).hexdigest()
    output_hash = hashlib.sha256(output_bytes).hexdigest()
    source = _MemoryStore({input_hash: input_bytes, output_hash: output_bytes})
    current = _MemoryStore()
    store = SourceBoundPayloadStore(
        mode=RunMode.REPLAY,
        source_store=source,
        current_store=current,
        source_refs={input_hash},
        output_refs={output_hash},
    )

    assert store.retrieve(input_hash) == input_bytes
    assert store.retrieve_bounded(input_hash, max_bytes=len(input_bytes)) == input_bytes
    assert store.retrieve_bounded(input_hash, max_bytes=len(input_bytes) - 1) is None
    assert current.reads == []
    with pytest.raises(IntegrityError, match="absent from source-run"):
        store.retrieve(output_hash)
    with pytest.raises(IntegrityError, match="no source-run payload evidence"):
        store.store(b"new live page")
    assert store.store(output_bytes) == output_hash
    assert store.restore_output(output_hash) == output_hash
    assert current.blobs == {output_hash: output_bytes}


def test_payload_corruption_and_verify_drift_fail_closed() -> None:
    content = b"original"
    content_hash = hashlib.sha256(content).hexdigest()
    source = _MemoryStore({content_hash: content})
    current = _MemoryStore({content_hash: b"changed"})
    store = SourceBoundPayloadStore(mode=RunMode.VERIFY, source_store=source, current_store=current, source_refs={content_hash})

    with pytest.raises(IntegrityError, match="hash"):
        store.retrieve(content_hash)
    source.blobs[content_hash] = b"corrupt source"
    with pytest.raises(IntegrityError, match="source-run hash"):
        store.retrieve(content_hash)


class _RefusedForOneRow(SourceRefusals):
    def __init__(self, row_id: str, ref: str) -> None:
        self._refusal = (row_id, ref)

    def refused(self, row_ids: tuple[str, ...], content_hash: str, *, node_id: str | None) -> RefusedReference | None:
        if not any((row_id, content_hash) == self._refusal for row_id in row_ids):
            return None
        return RefusedReference(content_hash, DependencyFailure.UNREGISTERED_PAYLOAD, ("blob_ref",), ("expand",))


def test_refused_reference_is_missing_only_while_its_own_row_is_read() -> None:
    content = b"registered between two rows"
    ref = hashlib.sha256(content).hexdigest()
    source = _MemoryStore({ref: content})
    store = SourceBoundPayloadStore(
        mode=RunMode.REPLAY, source_store=source, current_store=_MemoryStore(), source_refs=(ref,), refusals=_RefusedForOneRow("early", ref)
    )
    for rows in (("early",), ("late", "early")):
        with store.reading_rows(rows, node_id="expand"):
            assert not store.exists(ref)
            with pytest.raises(PayloadNotFoundError):
                store.retrieve(ref)
            with pytest.raises(PayloadNotFoundError):
                store.retrieve_bounded(ref, max_bytes=100)
    assert source.reads == []
    with store.reading_rows(("late",), node_id="expand"):
        assert store.exists(ref)
        assert store.retrieve(ref) == store.retrieve_bounded(ref, max_bytes=100) == content
    for malformed in ("", "not-a-digest"):
        assert not store.exists(malformed)
        with pytest.raises(PayloadNotFoundError):
            store.retrieve(malformed)


def test_replay_output_store_requires_exact_retained_source_bytes() -> None:
    content = b"archived processed response"
    content_hash = hashlib.sha256(content).hexdigest()
    source = _MemoryStore({content_hash: b"corrupt retained response"})
    current = _MemoryStore()
    store = SourceBoundPayloadStore(
        mode=RunMode.REPLAY,
        source_store=source,
        current_store=current,
        source_refs=(),
        output_refs={content_hash},
    )
    with pytest.raises(IntegrityError, match="source-run hash"):
        store.store(content)
    assert current.blobs == {}


@pytest.mark.parametrize(
    ("transform_class", "options", "body", "row_fields"),
    [
        (BlobCSVExpand, {}, b"id,name\n1,Alice\n", {}),
        (
            BlobJSONExpand,
            {"fields": ["document_id", "title", "sections"], "data_key": "documents"},
            b'{"documents":[{"document_id":"d1","title":"One","sections":[]}]}',
            {"blob_content_type": "application/json"},
        ),
        (BlobTextExpand, {}, b"alpha\nbeta\n", {}),
    ],
)
def test_blob_expanders_read_audited_source_bytes(
    transform_class: type,
    options: dict[str, object],
    body: bytes,
    row_fields: dict[str, object],
) -> None:
    content_hash = hashlib.sha256(body).hexdigest()
    source = _MemoryStore({content_hash: body})
    current = _MemoryStore()
    transform = transform_class({"schema": {"mode": "observed"}, "blob_ref_field": "blob_ref", **options})
    transform._payload_store = SourceBoundPayloadStore(
        mode=RunMode.REPLAY,
        source_store=source,
        current_store=current,
        source_refs={content_hash},
    )

    result = transform.process(
        make_pipeline_row({"url": "https://example.test/blob", "blob_ref": content_hash, **row_fields}), make_context()
    )

    assert result.status == "success"
    assert result.rows is not None and len(result.rows) >= 1
    assert source.reads == [content_hash]
    assert current.reads == []


def _replay_graph(plugin: str, **options: object) -> ExecutionGraph:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("expand", node_type=NodeType.TRANSFORM, plugin_name="passthrough")
    consumer = {"pdf_rasterize": "pdf-node", "web_scrape": "web-node"}.get(plugin, "consumer")
    graph.add_node(consumer, node_type=NodeType.TRANSFORM, plugin_name=plugin, config=options)
    graph.add_edge("input", "expand", label="continue")
    graph.add_edge("expand", consumer, label="continue")
    graph.set_pipeline_nodes(["expand", consumer])
    graph.set_node_step_map(graph.build_step_map())
    return graph


def _pdf_call(store: _MemoryStore, state_id: str, source_ref: str, receipt: dict[str, object]) -> Call:
    request = PDFRasterize({"schema": {"mode": "observed"}})._render_request(source_ref)
    return Call(
        effect_class=CallEffect.READS,
        settled_at=datetime.now(UTC),
        call_id="pdf-call",
        call_index=0,
        call_type=CallType.FILESYSTEM,
        status=CallStatus.SUCCESS,
        state_id=state_id,
        created_at=datetime.now(UTC),
        request_ref=store.store(canonical_json(request).encode()),
        request_hash=stable_hash(request),
        response_ref=store.store(canonical_json(receipt).encode()),
        response_hash=stable_hash(receipt),
    )


def test_payload_collector_binds_row_token_and_pdf_receipt_refs() -> None:
    graph = _replay_graph("pdf_rasterize")
    source_bytes = b"source blob"
    output_bytes = b"rendered page"
    source_ref = hashlib.sha256(source_bytes).hexdigest()
    output_ref = hashlib.sha256(output_bytes).hexdigest()
    token_bytes = checkpoint_dumps(
        {"data": {"blob_ref": source_ref}, "contract": SchemaContract(mode="OBSERVED", fields=(), locked=False).to_checkpoint_format()}
    ).encode()
    token_ref = hashlib.sha256(token_bytes).hexdigest()
    store = _MemoryStore({source_ref: source_bytes, output_ref: output_bytes, token_ref: token_bytes})
    state = NodeStateCompleted(
        state_id="pdf-state",
        token_id="token",
        node_id="pdf-node",
        step_index=1,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.COMPLETED,
        input_hash="0" * 64,
        output_hash="1" * 64,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        duration_ms=1.0,
    )
    receipt = {
        "format": "pdf_rasterize/v2",
        "renderer_identity": "a" * 64,
        "outcome_kind": "rasterized",
        "result_status": "success",
        "rows": [{"page_number": 1, "page_blob_ref": output_ref}],
        "rendered": [{"page_number": 1, "page_ref": output_ref}],
        "page_count": 1,
        "refused": [],
        "success_reason": {"action": "rasterized"},
        "error_reason": None,
    }
    call = _pdf_call(store, state.state_id, source_ref, receipt)
    query = SimpleNamespace(
        iter_rows_for_run=lambda run_id: [
            [
                SimpleNamespace(
                    row_id="source-row",
                    source_node_id="input",
                    source_row_index=0,
                    source_data_ref=stable_hash({"blob_ref": source_ref, "unrelated_hash": "f" * 64}),
                )
            ]
        ],
        get_row_data=lambda row_id: RowDataResult(state=RowDataState.AVAILABLE, data={"blob_ref": source_ref, "unrelated_hash": "f" * 64}),
        get_all_tokens_for_run=lambda run_id: [
            SimpleNamespace(
                token_id="token",
                row_id="source-row",
                token_data_ref=token_ref,
                join_group_id=None,
                step_in_pipeline=graph.get_node_step_map()["expand"],
            )
        ],
        get_all_node_states_for_run=lambda run_id: [state],
        get_all_calls_for_run=lambda run_id: [call],
    )
    factory = SimpleNamespace(
        query=query,
        data_flow=SimpleNamespace(get_nodes=lambda run_id: [SimpleNamespace(node_id="pdf-node", plugin_name="pdf_rasterize")]),
        execution=SimpleNamespace(get_call_response_data=lambda call_id: CallDataResult(state=CallDataState.AVAILABLE, data=receipt)),
    )

    refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert refs.input_refs == {source_ref}
    assert refs.output_refs == {output_ref}
    assert source_ref in store.reads and output_ref in store.reads

    factory.execution.get_call_response_data = lambda _: CallDataResult(state=CallDataState.AVAILABLE, data={"format": []})
    with pytest.raises(AuditIntegrityError, match="typed PDF render receipt"):
        collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)

    query.get_all_calls_for_run = lambda run_id: []
    with pytest.raises(AuditIntegrityError, match="without typed render receipts"):
        collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)


def test_payload_collector_reads_blob_ref_from_token_envelope() -> None:
    graph = _replay_graph("blob_text_expand")
    body = b"expanded token input"
    ref = hashlib.sha256(body).hexdigest()
    token_bytes = checkpoint_dumps(
        {"data": {"blob_ref": ref}, "contract": SchemaContract(mode="OBSERVED", fields=(), locked=False).to_checkpoint_format()}
    ).encode()
    token_ref = hashlib.sha256(token_bytes).hexdigest()
    store = _MemoryStore({ref: body, token_ref: token_bytes})
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _run_id: [],
            get_all_tokens_for_run=lambda _run_id: [
                SimpleNamespace(
                    token_id="child",
                    row_id="row",
                    token_data_ref=token_ref,
                    join_group_id=None,
                    step_in_pipeline=graph.get_node_step_map()["expand"],
                )
            ],
            get_all_node_states_for_run=lambda _run_id: [],
            get_all_calls_for_run=lambda _run_id: [],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _run_id: []),
    )

    refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)

    assert refs.input_refs == {ref}

    factory.query.get_all_tokens_for_run = lambda _: [
        SimpleNamespace(token_id="child", row_id="row", token_data_ref=token_ref, join_group_id=None, step_in_pipeline=900)
    ]
    with pytest.raises(AuditIntegrityError, match="step"):
        collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)


def test_payload_collector_reads_configured_image_ref_list() -> None:
    images = [b"image one", b"image two"]
    refs = [hashlib.sha256(body).hexdigest() for body in images]
    store = _MemoryStore(dict(zip(refs, images, strict=True)))
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _run_id: [
                [SimpleNamespace(row_id="row", source_node_id="input", source_row_index=0, source_data_ref=stable_hash({"photos": refs}))]
            ],
            get_row_data=lambda _row_id: RowDataResult(state=RowDataState.AVAILABLE, data={"photos": refs}),
            get_all_tokens_for_run=lambda _run_id: [],
            get_all_node_states_for_run=lambda _run_id: [],
            get_all_calls_for_run=lambda _run_id: [],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _run_id: []),
    )

    graph = _replay_graph("llm", image_inputs=[{"field": "photos", "format": "png"}])
    collected = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)

    assert collected.input_refs == set(refs)


def test_payload_collector_admits_only_configured_multipart_file_refs() -> None:
    graph = _replay_graph("web_scrape", method="POST", request_multipart_field="parts")
    body = b"signed public registry form attachment"
    ref = hashlib.sha256(body).hexdigest()
    unrelated = "f" * 64
    row = {
        "parts": [
            {"name": "q", "value": "company"},
            {"name": "attachment", "blob_ref": ref, "filename": "query.txt", "content_type": "text/plain"},
        ],
        "unrelated": [{"name": "file", "blob_ref": unrelated, "filename": "x.txt", "content_type": "text/plain"}],
    }
    store = _MemoryStore({ref: body})
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _run_id: [
                [SimpleNamespace(row_id="row", source_node_id="input", source_row_index=0, source_data_ref=stable_hash(row))]
            ],
            get_row_data=lambda _row_id: RowDataResult(state=RowDataState.AVAILABLE, data=row),
            get_all_tokens_for_run=lambda _run_id: [],
            get_all_node_states_for_run=lambda _run_id: [],
            get_all_calls_for_run=lambda _run_id: [],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _run_id: []),
    )

    collected = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert collected.input_refs == {ref}
    assert collected.accepted_readers == {("row", "web-node", ref)}
    assert store.reads == []

    row["parts"] = "malformed"
    malformed = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert malformed.input_refs == set()

    row["parts"] = [
        {"name": "attachment", "blob_ref": ref, "filename": "query.txt", "content_type": "text/plain"},
        {"name": "broken"},
    ]
    partially_malformed = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert partially_malformed.input_refs == set()

    row["parts"] = [{"name": "file", "blob_ref": unrelated, "filename": "x.txt", "content_type": "text/plain"}]
    missing_blob = collect_source_payload_refs(factory, "source-run", source_store=store, graph=graph)
    assert missing_blob.input_refs == {unrelated}
    assert unrelated not in store.reads


@pytest.mark.parametrize("status", [CallStatus.SUCCESS, CallStatus.SENT])
def test_payload_collector_accepts_failed_pdf_state_with_refusal_receipt(status: CallStatus) -> None:
    now = datetime.now(UTC)
    state = NodeStateFailed(
        state_id="pdf-failed",
        token_id="token",
        node_id="pdf-node",
        step_index=1,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.FAILED,
        input_hash="0" * 64,
        started_at=now,
        completed_at=now,
        duration_ms=1.0,
        error_json='{"exception":"refused"}',
    )
    store = _MemoryStore()
    receipt = {
        "format": "pdf_rasterize/v2",
        "renderer_identity": "a" * 64,
        "outcome_kind": "document_refusal",
        "result_status": "error",
        "page_count": None,
        "refused": [],
        "success_reason": None,
        "error_reason": {"reason": "document_refusal"},
        "rows": [],
        "rendered": [],
    }
    call = _pdf_call(store, state.state_id, store.store(b"refused document"), receipt)
    if status is CallStatus.SENT:
        call = replace(call, status=status, settled_at=None, response_ref=None, response_hash=None)
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _run_id: [],
            get_all_tokens_for_run=lambda _run_id: [],
            get_all_node_states_for_run=lambda _run_id: [state],
            get_all_calls_for_run=lambda _run_id: [call],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _run_id: [SimpleNamespace(node_id="pdf-node", plugin_name="pdf_rasterize")]),
        execution=SimpleNamespace(get_call_response_data=lambda _call_id: CallDataResult(state=CallDataState.AVAILABLE, data=receipt)),
    )

    if status is CallStatus.SENT:
        with pytest.raises(AuditIntegrityError, match="successful filesystem receipt"):
            collect_source_payload_refs(factory, "source-run", source_store=store, graph=_replay_graph("pdf_rasterize"))
    else:
        refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=_replay_graph("pdf_rasterize"))
        assert refs.input_refs == frozenset()


def test_payload_collector_refuses_receipt_on_unfinished_pdf_state() -> None:
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda _run_id: [],
            get_all_tokens_for_run=lambda _run_id: [],
            get_all_node_states_for_run=lambda _run_id: [SimpleNamespace(state_id="open", node_id="pdf-node")],
            get_all_calls_for_run=lambda _run_id: [
                SimpleNamespace(call_id="pdf-call", call_type=CallType.FILESYSTEM, status=CallStatus.SUCCESS, state_id="open")
            ],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda _run_id: [SimpleNamespace(node_id="pdf-node", plugin_name="pdf_rasterize")]),
    )

    with pytest.raises(AuditIntegrityError, match=r"PDF call.*nonterminal"):
        collect_source_payload_refs(factory, "source-run", source_store=_MemoryStore(), graph=_replay_graph("pdf_rasterize"))


@pytest.mark.parametrize("canonical", [True, False])
def test_payload_collector_authorizes_only_audited_web_output_hash(canonical: bool) -> None:
    processed = b"verified page text"
    processed_ref = hashlib.sha256(processed).hexdigest()
    store = _MemoryStore({processed_ref: processed})
    reason = {"action": "enriched", "metadata": {"fetch_response_processed_hash": processed_ref}}
    state = NodeStateCompleted(
        state_id="web-state",
        token_id="token",
        node_id="web-node",
        step_index=1,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.COMPLETED,
        input_hash="0" * 64,
        output_hash="1" * 64,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        duration_ms=1.0,
        success_reason_json=canonical_json(reason) if canonical else json.dumps(reason),
    )
    factory = SimpleNamespace(
        query=SimpleNamespace(
            iter_rows_for_run=lambda run_id: [
                [
                    SimpleNamespace(
                        row_id="row",
                        source_node_id="input",
                        source_row_index=0,
                        source_data_ref=stable_hash({"url": "https://example.org/"}),
                    )
                ]
            ],
            get_row_data=lambda row_id: RowDataResult(state=RowDataState.AVAILABLE, data={"url": "https://example.org/"}),
            get_all_tokens_for_run=lambda run_id: [],
            get_all_node_states_for_run=lambda run_id: [state],
            get_all_calls_for_run=lambda run_id: [],
        ),
        data_flow=SimpleNamespace(get_nodes=lambda run_id: []),
    )
    if not canonical:
        with pytest.raises(AuditIntegrityError, match="canonical fetch evidence"):
            collect_source_payload_refs(factory, "source-run", source_store=store, graph=_replay_graph("web_scrape"))
        assert not store.reads
        return
    refs = collect_source_payload_refs(factory, "source-run", source_store=store, graph=_replay_graph("web_scrape"))
    assert refs.input_refs == frozenset()
    assert refs.output_refs == {processed_ref}
