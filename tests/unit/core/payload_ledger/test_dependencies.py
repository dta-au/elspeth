"""The same graph-bound payload declarations apply to new and replayed envelopes."""

from __future__ import annotations

from hashlib import sha256

import pytest

from elspeth.contracts.enums import NodeType, RoutingMode
from elspeth.contracts.errors import AuditIntegrityError, TransformSuccessReason
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.payload_dependencies import (
    DependencyFailure,
    DependencyKind,
    DependencyManifest,
    PayloadDependency,
    PayloadDependencyError,
)
from elspeth.contracts.pdf_render import PDF_RENDER_FORMAT, PDFRenderReceiptData
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.contracts.types import CoalesceName, CollectorName, RowUnionName
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.plugins.transforms.llm.image_inputs import ImageInputConfig, resolve_image_parts
from elspeth.plugins.transforms.web_scrape import _parse_multipart_parts
from elspeth.testing import make_pipeline_row
from tests.unit.core.dag.test_builder_collectors import _build_expand_outer_fork_inner
from tests.unit.core.dag.test_group_bindings import _build_fork_row_union_graph

_X = "a" * 64
_Y = "b" * 64
_PART = {"name": "picture", "blob_ref": _X, "filename": "photo.png", "content_type": "image/png"}


def _single(
    plugin: str, *, declared: frozenset[str] = frozenset(), strings: frozenset[str] = frozenset(), **options: object
) -> PayloadDependencyPlan:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node(
        "read",
        node_type=NodeType.TRANSFORM,
        plugin_name=plugin,
        config=options,
        declared_input_fields=declared,
        declared_string_input_fields=strings,
    )
    graph.add_edge("input", "read", label="continue")
    return PayloadDependencyPlan.from_graph(graph)


def _fork() -> PayloadDependencyPlan:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("independent", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("choose", node_type=NodeType.GATE, plugin_name="gate")
    graph.add_node("save", node_type=NodeType.SINK, plugin_name="json")
    graph.add_node("scalar", node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": "candidate"})
    graph.add_node(
        "upload",
        node_type=NodeType.TRANSFORM,
        plugin_name="web_scrape",
        config={"method": "POST", "request_multipart_field": "candidate"},
    )
    graph.add_edge("independent", "save", label="continue")
    graph.add_edge("input", "choose", label="continue")
    graph.add_edge("choose", "save", label="ordinary")
    graph.add_edge("choose", "scalar", label="text")
    graph.add_edge("choose", "upload", label="parts", mode=RoutingMode.COPY)
    return PayloadDependencyPlan.from_graph(graph)


@pytest.mark.parametrize(
    ("plugin", "options", "valid"),
    [
        ("blob_csv_expand", {"blob_ref_field": "item"}, _X),
        ("blob_json_expand", {"blob_ref_field": "item", "format": "json"}, _X),
        ("blob_text_expand", {"blob_ref_field": "item"}, _X),
        ("pdf_rasterize", {"blob_ref_field": "item"}, _X),
        ("aws_textract_inline_analysis", {"blob_ref_field": "item"}, _X),
        ("web_scrape", {"request_multipart_field": "item"}, [_PART]),
        ("llm", {"image_inputs": [{"field": "item", "format": "png"}]}, _X),
    ],
)
def test_absent_declared_input_reaches_transform_preflight(plugin: str, options: dict[str, object], valid: object) -> None:
    plan = _single(plugin, declared=frozenset({"item"}), **options)
    for node_id in ("input", "read"):
        assert plan.classify({"unrelated": _Y}, node_id=node_id) == DependencyManifest()
        assert plan.classify(make_pipeline_row({"unrelated": _Y}), node_id=node_id) == DependencyManifest()
        assert plan.classify({"item": valid}, node_id=node_id).require_runnable().digests == {_X}
        for invalid in (None, "invalid"):
            with pytest.raises(PayloadDependencyError):
                plan.classify({"item": invalid}, node_id=node_id).require_runnable()


@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        ("blob_json_expand", {"blob_ref_field": "item", "content_type_field": "mime"}),
        ("llm", {"image_inputs": [{"field": "item", "format_field": "mime"}]}),
    ],
)
def test_absent_declared_mime_defers_to_preflight_and_keeps_the_reference(plugin: str, options: dict[str, object]) -> None:
    plan = _single(plugin, declared=frozenset({"item", "mime"}), **options)
    assert plan.classify({"item": _X}, node_id="input").require_runnable().digests == {_X}
    for invalid in (None, "invalid"):
        with pytest.raises(PayloadDependencyError):
            plan.classify({"item": invalid}, node_id="input").require_runnable()
        with pytest.raises(PayloadDependencyError):
            plan.classify({"item": _X, "mime": invalid}, node_id="input").require_runnable()
    undeclared = _single(plugin, declared=frozenset({"item"}), **options)
    with pytest.raises(PayloadDependencyError):
        undeclared.classify({"item": _X}, node_id="input").require_runnable()


@pytest.mark.parametrize(
    "plugin",
    ["blob_text_expand", "blob_csv_expand", "blob_json_expand", "pdf_rasterize", "aws_textract_inline_analysis"],
)
def test_declared_string_consumer_can_route_type_errors_without_a_reference(plugin: str) -> None:
    names = frozenset({"blob_ref"})
    plan = _single(plugin, declared=names, strings=names)
    for node_id in ("input", "read"):
        for value in (12, False, None, [_X]):
            assert plan.classify({"blob_ref": value}, node_id=node_id) == DependencyManifest()
        assert plan.classify({"blob_ref": _X, "blob_content_type": "application/json"}, node_id=node_id).require_runnable().digests == {_X}
        with pytest.raises(PayloadDependencyError):
            plan.classify({"blob_ref": "invalid"}, node_id=node_id).require_runnable()
    producer = _single("blob_fetch", declared=names, strings=names)
    with pytest.raises(PayloadDependencyError):
        producer.classify({"blob_ref": 12}, node_id="read", after_node=True).require_runnable()


def test_declared_string_mime_type_error_retains_the_valid_payload_for_row_handling() -> None:
    names = frozenset({"blob_ref", "blob_content_type"})
    plan = _single("blob_json_expand", declared=names, strings=names)
    for node_id in ("input", "read"):
        for value in (12, False, None, ["application/json"]):
            row = {"blob_ref": _X, "blob_content_type": value}
            assert plan.classify(row, node_id=node_id).require_runnable().digests == {_X}
        with pytest.raises(PayloadDependencyError):
            plan.classify({"blob_ref": _X, "blob_content_type": "unknown"}, node_id=node_id).require_runnable()


def test_absent_declared_image_does_not_drop_another_input_or_excuse_missing_output() -> None:
    plan = _single(
        "llm",
        declared=frozenset({"missing", "picture"}),
        image_inputs=[{"field": "missing", "format": "png"}, {"field": "picture", "format": "png"}],
    )
    assert plan.classify({"picture": _X}, node_id="input").require_runnable().digests == {_X}
    with pytest.raises(PayloadDependencyError):
        plan.classify({"picture": "invalid"}, node_id="input").require_runnable()
    producer = _single("blob_fetch", declared=frozenset({"item"}), blob_ref_field="item")
    with pytest.raises(PayloadDependencyError):
        producer.classify({}, node_id="read", after_node=True).require_runnable()


def test_absent_input_preflight_follows_the_declared_consumer_through_a_rename() -> None:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("rename", node_type=NodeType.TRANSFORM, plugin_name="field_mapper", renamed_input_fields={"old": "doc"})
    graph.add_node(
        "read",
        node_type=NodeType.TRANSFORM,
        plugin_name="pdf_rasterize",
        config={"blob_ref_field": "doc"},
        declared_input_fields=frozenset({"doc"}),
    )
    graph.add_edge("input", "rename", label="continue")
    graph.add_edge("rename", "read", label="continue")
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.classify({"doc": _Y}, node_id="input") == DependencyManifest()
    assert plan.classify({"old": _X}, node_id="input").require_runnable().entries == (
        PayloadDependency(_X, "read", "old", DependencyKind.SCALAR),
    )
    with pytest.raises(PayloadDependencyError):
        plan.classify({"old": None}, node_id="input").require_runnable()


@pytest.mark.parametrize("value", [_X, "ordinary", [_PART]])
def test_ordinary_fields_on_other_routes_never_become_references(value: object) -> None:
    plan = _fork()
    row = {"candidate": value}
    assert plan.classify(row, node_id="independent") == DependencyManifest()
    assert plan.classify(row, node_id="choose", route_label="ordinary") == DependencyManifest()
    with pytest.raises(AuditIntegrityError):
        plan.classify(row, node_id="choose", route_label="unknown")
    with pytest.raises(AuditIntegrityError):
        plan.classify(row, node_id="unknown")


def test_unresolved_routes_retain_distinct_valid_evidence_and_rejections() -> None:
    plan = _fork()
    row = {"candidate": [_PART]}
    all_routes = plan.classify(row, node_id="input")
    upload = plan.classify(row, node_id="choose", route_label="parts")
    scalar = plan.classify(row, node_id="choose", route_label="text")
    assert (
        all_routes.entries
        == upload.require_runnable().entries
        == (PayloadDependency(_X, "upload", "candidate", DependencyKind.MULTIPART, 0),)
    )
    assert all_routes.rejections == scalar.rejections
    assert [(r.node_id, r.field, r.failure) for r in scalar.rejections] == [("scalar", "candidate", DependencyFailure.NON_STRING_REF)]
    assert not scalar.digests
    with pytest.raises(PayloadDependencyError) as rejected:
        all_routes.require_runnable()
    assert rejected.value.manifest == all_routes
    assert plan.classify({"candidate": _X}, node_id="choose", route_label="text").digests == {_X}
    assert plan.classify(row, node_id="upload", after_node=True) == DependencyManifest()


@pytest.mark.parametrize("plugin", ["blob_csv_expand", "blob_json_expand"])
def test_field_mode_never_adopts_a_homonymous_blob_column(plugin: str) -> None:
    plan = _single(plugin, source="field", text_field="body")
    assert plan.classify({"body": _X, "blob_ref": _Y}, node_id="input") == DependencyManifest()


@pytest.mark.parametrize(
    "plugin", ["blob_text_expand", "blob_csv_expand", "blob_json_expand", "aws_textract_inline_analysis", "pdf_rasterize"]
)
def test_scalar_uses_configured_field_only_and_rejects_invalid_refs(plugin: str) -> None:
    plan = _single(plugin, blob_ref_field="chosen", **({"format": "json"} if plugin == "blob_json_expand" else {}))
    valid = plan.classify({"chosen": _X, "blob_ref": _Y}, node_id="read")
    assert valid.require_runnable().entries == (PayloadDependency(_X, "read", "chosen", DependencyKind.SCALAR),)
    missing = plan.classify({}, node_id="read").rejections[0]
    assert missing.failure.value == ("missing_blob_ref_field" if plugin == "blob_csv_expand" else "missing_field")
    for ref in (_X.upper(), _X + "\n", 4, None):
        invalid = plan.classify({"chosen": ref}, node_id="read")
        assert len(invalid.rejections) == 1
        assert not invalid.entries
        if type(ref) is str:
            assert invalid.rejections[0].failure.value == (
                "invalid_payload_ref" if plugin == "aws_textract_inline_analysis" else "invalid_blob_ref"
            )
        else:
            assert invalid.rejections[0].failure == DependencyFailure.NON_STRING_REF


def test_field_projection_follows_rename_and_stops_before_new_outputs() -> None:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("fetch", node_type=NodeType.TRANSFORM, plugin_name="blob_fetch", config={"blob_ref_field": "fetched"})
    graph.add_node("rename", node_type=NodeType.TRANSFORM, plugin_name="field_mapper", renamed_input_fields={"fetched": "doc"})
    graph.add_node("read", node_type=NodeType.TRANSFORM, plugin_name="pdf_rasterize", config={"blob_ref_field": "doc"})
    graph.add_edge("input", "fetch", label="continue")
    graph.add_edge("fetch", "rename", label="continue")
    graph.add_edge("rename", "read", label="continue")
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.classify({"fetched": _Y, "doc": _Y}, node_id="input") == DependencyManifest()
    manifest = plan.classify({"fetched": _X}, node_id="fetch", after_node=True)
    assert manifest.require_runnable().digests == {_X}
    assert {entry.node_id for entry in manifest.entries} == {"fetch", "read"}
    assert plan.classify({"doc": _X}, node_id="rename", after_node=True).require_runnable().digests == {_X}


def test_multipart_admission_preserves_order_and_rejects_partial_wrapper() -> None:
    plan = _single("web_scrape", method="POST", request_multipart_field="files")
    parts = [{"name": "note", "value": _Y}, _PART, _PART]
    actual = _parse_multipart_parts(parts)
    manifest = plan.classify(make_pipeline_row({"files": parts}), node_id="input")
    assert manifest.require_runnable().entries == tuple(
        PayloadDependency(part.blob_ref, "read", "files", DependencyKind.MULTIPART, i)
        for i, part in enumerate(actual)
        if part.blob_ref is not None
    )
    assert manifest.digests == {_X}
    assert len({e.location for e in manifest.entries}) == 2
    for invalid in ([], [_PART, {**_PART, "path": "local"}], [{**_PART, "filename": "a/b"}], [_PART] * 257):
        with pytest.raises(ValueError):
            _parse_multipart_parts(invalid)
        refused = plan.classify({"files": invalid}, node_id="read")
        assert not refused.entries
        assert refused.rejections[0].failure == DependencyFailure.INVALID_MULTIPART
    tiny = _single("web_scrape", method="POST", request_multipart_field="files", http={"max_request_body_bytes": 16})
    limited = tiny.classify({"files": parts}, node_id="read")
    assert limited.rejections[0].failure == DependencyFailure.BODY_TOO_LARGE
    assert not limited.entries


@pytest.mark.parametrize("value", [None, []])
def test_optional_images_skip_absent_or_empty_values_without_demanding_mime(value: object) -> None:
    plan = _single("llm", image_inputs=[{"field": "pictures", "format_field": "mime", "required": False}])
    assert plan.classify({}, node_id="input") == DependencyManifest()
    assert plan.classify({"pictures": value}, node_id="read") == DependencyManifest()


@pytest.mark.parametrize(
    ("row", "failure"),
    [
        ({}, "missing_field"),
        ({"pictures": []}, "empty_image_list"),
        ({"pictures": _X}, "missing_field"),
        ({"pictures": _X, "mime": "application/pdf"}, "unmapped_image_mime"),
        ({"pictures": [_X, _Y], "mime": "image/png"}, "too_many_images"),
        ({"pictures": [3], "mime": "image/png"}, "non_string_ref"),
        ({"pictures": [_X.upper()], "mime": "image/png"}, "invalid_payload_ref"),
    ],
)
def test_image_refusals_match_the_consumer_without_accessing_bytes(row: dict[str, object], failure: str) -> None:
    spec = ImageInputConfig(field="pictures", format_field="mime")
    plan = _single("llm", image_inputs=[spec.model_dump()], max_images_per_call=1)
    frozen = make_pipeline_row(row)
    result = resolve_image_parts(frozen, payload_store=None, specs=[spec], max_image_bytes=1000, max_images_per_call=1)
    assert not isinstance(result, tuple)
    assert result.reason is not None
    assert (result.reason["error_type"] if "error_type" in result.reason else result.reason["reason"]) == failure
    refused = plan.classify(frozen, node_id="read")
    assert not refused.entries
    assert refused.rejections[0].failure.value == failure


def test_image_limits_count_across_fields_and_identity_includes_the_slot() -> None:
    specs = [{"field": "a", "format": "png"}, {"field": "b", "format": "jpeg"}]
    row = {"a": [_X, _X], "b": _Y}
    plan = _single("llm", image_inputs=specs)
    manifest = plan.classify(row, node_id="input")
    assert manifest.require_runnable().digests == {_X, _Y}
    assert {(e.field, e.index) for e in manifest.entries} == {("a", 0), ("a", 1), ("b", None)}
    limited = _single("llm", image_inputs=specs, max_images_per_call=2).classify(row, node_id="read")
    assert not limited.entries
    assert limited.rejections[0].failure == DependencyFailure.TOO_MANY_IMAGES


def test_blob_rows_descriptor_is_bound_to_the_right_source_row() -> None:
    graph = ExecutionGraph()
    descriptors = [
        {
            "blob_id": f"00000000-0000-4000-a000-00000000000{i}",
            "payload_ref": ref,
            "filename": "x.png",
            "mime_type": "image/png",
            "size_bytes": 1,
        }
        for i, ref in enumerate((_X, _Y))
    ]
    graph.add_node("files", node_type=NodeType.SOURCE, plugin_name="blob_rows", config={"blobs": descriptors})
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.source_dependencies("files").require_runnable().digests == {_X, _Y}
    row = {"blob_id": descriptors[0]["blob_id"], "blob_ref": _X}
    assert plan.classify(row, node_id="files").require_runnable().digests == {_X}
    mismatch = plan.classify({**row, "blob_ref": _Y}, node_id="files")
    assert not mismatch.entries
    assert mismatch.rejections[0].failure == DependencyFailure.SOURCE_MISMATCH


def test_dynamic_and_routing_declarations_are_explicit_and_replay_checks_the_location() -> None:
    reason = b'{"reason":"ok"}'
    digest = sha256(reason).hexdigest()
    route = DependencyManifest.routing(digest, node_id="choose", reason_bytes=reason)
    assert route.require_runnable().digests == {digest}
    with pytest.raises(AuditIntegrityError):
        DependencyManifest.routing(_X, node_id="choose", reason_bytes=reason)
    adopted = DependencyManifest.dynamic(digest, node_id="read", field="document")
    assert adopted.digests == route.digests
    adopted.require_match(adopted)
    with pytest.raises(AuditIntegrityError):
        adopted.require_match(route)
    with pytest.raises(ValueError):
        DependencyManifest.dynamic("bad", node_id="read", field="document")


def test_fetch_metadata_uses_the_producer_and_real_hash_field_only() -> None:
    reason: TransformSuccessReason = {
        "action": "enriched",
        "metadata": {"fetch_payload_hash": _X, "fetch_response_processed_hash": _Y, "fetch_request_hash": "ordinary"},
    }
    fetched = _single("blob_fetch").fetch_dependencies("read", reason)
    processed = _single("web_scrape").fetch_dependencies("read", reason)
    assert fetched.entries == (PayloadDependency(_X, "read", "fetch_payload_hash", DependencyKind.FETCH),)
    assert processed.entries == (PayloadDependency(_Y, "read", "fetch_response_processed_hash", DependencyKind.PROCESSED),)
    assert _single("llm").fetch_dependencies("read", reason) == DependencyManifest()
    with pytest.raises(AuditIntegrityError):
        _single("blob_fetch").fetch_dependencies("read", {"action": "enriched", "metadata": {"fetch_payload_hash": "malformed"}})
    with pytest.raises(AuditIntegrityError):
        _single("web_scrape").fetch_dependencies("read", {"action": "enriched", "metadata": {"fetch_request_hash": _X}})
    with pytest.raises(AuditIntegrityError):
        _single("blob_fetch").fetch_dependencies("read", {"action": "mapped", "metadata": {"fetch_payload_hash": _X}})
    with pytest.raises(AuditIntegrityError):
        _single("blob_fetch").fetch_dependencies("read", {"action": "enriched"})


@pytest.mark.parametrize(("plugin", "field"), [("blob_fetch", "fetch_payload_hash"), ("web_scrape", "fetch_response_processed_hash")])
def test_serialized_fetch_dependencies_match_typed_evidence(plugin: str, field: str) -> None:
    plan = _single(plugin)
    reason: TransformSuccessReason = {"action": "enriched", "metadata": {field: _X}}
    encoded = canonical_json(reason)
    assert plan.fetch_dependencies_from_json("read", encoded) == plan.fetch_dependencies("read", reason)
    assert _single("llm").fetch_dependencies_from_json("read", None) == DependencyManifest()
    for invalid in (
        None,
        "{",
        "null",
        "[]",
        " " + encoded,
        canonical_json({"action": "enriched", "metadata": {"other": _X}}),
        canonical_json({"action": "mapped", "metadata": {field: _X}}),
    ):
        with pytest.raises(AuditIntegrityError):
            plan.fetch_dependencies_from_json("read", invalid)


def _receipt() -> PDFRenderReceiptData:
    return {
        "format": PDF_RENDER_FORMAT,
        "renderer_identity": _Y,
        "outcome_kind": "rasterized",
        "page_count": 1,
        "rendered": [
            {"page_number": 1, "page_ref": _X, "width_px": 1, "height_px": 2, "size_bytes": 10, "worker_size_bytes": 10, "text": None}
        ],
        "refused": [],
        "result_status": "success",
        "rows": [{"n": 1, "output": _X, "page_blob_ref": _Y}],
        "success_reason": {"action": "rasterized"},
        "error_reason": None,
    }


def test_pdf_declaration_requires_current_receipt_and_matching_configured_output() -> None:
    plan = _single("pdf_rasterize", page_number_field="n", page_blob_ref_field="output")
    receipt = _receipt()
    assert plan.pdf_dependencies("read", receipt).entries == (PayloadDependency(_X, "read", "rendered.page_ref", DependencyKind.PDF, 0),)
    with pytest.raises(AuditIntegrityError):
        _single("llm").pdf_dependencies("read", receipt)
    receipt["rows"] = [{"n": 1, "output": _Y}]
    with pytest.raises(AuditIntegrityError):
        plan.pdf_dependencies("read", receipt)
    receipt = _receipt()
    receipt["format"] = "pdf_rasterize/v1"
    with pytest.raises(AuditIntegrityError):
        plan.pdf_dependencies("read", receipt)
    receipt = _receipt()
    receipt["rendered"][0]["page_number"] = 2
    with pytest.raises(AuditIntegrityError):
        plan.pdf_dependencies("read", receipt)


def test_pdf_failed_mapping_never_adopts_the_unpublished_page() -> None:
    plan = _single("pdf_rasterize")
    receipt = _receipt()
    receipt["result_status"] = "error"
    receipt["success_reason"] = None
    receipt["error_reason"] = {"reason": "invalid_input"}
    receipt["rows"] = []
    receipt["rendered"][0]["page_ref"] = None
    assert plan.pdf_dependencies("read", receipt) == DependencyManifest()
    receipt["rendered"][0]["page_ref"] = _X
    with pytest.raises(AuditIntegrityError):
        plan.pdf_dependencies("read", receipt)


def test_resolved_route_and_consumer_rename_are_part_of_replay_evidence() -> None:
    plan = _fork()
    scalar = plan.classify({"candidate": _X}, node_id="choose", route_label="text")
    multipart = plan.classify({"candidate": [_PART]}, node_id="choose", route_label="parts")
    assert scalar.digests == multipart.digests == {_X}
    with pytest.raises(AuditIntegrityError):
        scalar.require_match(multipart)
    with pytest.raises(AuditIntegrityError):
        plan.classify({"candidate": [_PART]}, node_id="input").require_match(multipart)


def test_json_inferred_format_is_checked_before_a_read() -> None:
    plan = _single("blob_json_expand")
    for value in (None, "application/pdf", 4):
        refused = plan.classify({"blob_ref": _X, "blob_content_type": value}, node_id="read")
        assert not refused.entries
        assert refused.rejections[0].failure == DependencyFailure.UNSUPPORTED_CONTENT_TYPE
    assert plan.classify({"blob_ref": _X, "blob_content_type": "Application/JSON; charset=utf-8"}, node_id="read").digests == {_X}


def test_source_rejects_a_malformed_descriptor_before_admitting_its_ref() -> None:
    graph = ExecutionGraph()
    descriptor = {"blob_id": "bad-uuid", "payload_ref": _X, "filename": "x.png", "mime_type": "image/png", "size_bytes": 1}
    graph.add_node("files", node_type=NodeType.SOURCE, plugin_name="blob_rows", config={"blobs": [descriptor]})
    with pytest.raises(AuditIntegrityError):
        PayloadDependencyPlan.from_graph(graph)


def test_two_valid_unresolved_consumers_keep_distinct_locations_for_one_digest() -> None:
    graph = ExecutionGraph()
    graph.add_node("choose", node_type=NodeType.GATE, plugin_name="gate")
    for consumer in ("left", "right"):
        graph.add_node(consumer, node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand")
        graph.add_edge("choose", consumer, label=consumer)
    plan = PayloadDependencyPlan.from_graph(graph)
    both = plan.classify({"blob_ref": _X}, node_id="choose")
    assert {entry.node_id for entry in both.entries} == {"left", "right"}
    assert both.require_runnable().digests == {_X}
    for label in ("left", "right"):
        assert {entry.node_id for entry in plan.classify({"blob_ref": _X}, node_id="choose", route_label=label).entries} == {label}


def test_contract_lookups_follow_the_consumers_literal_or_original_header_policy() -> None:
    field = FieldContract.inferred("blob_ref", "Blob Ref", _X)
    row = PipelineRow({"blob_ref": _X}, SchemaContract(mode="OBSERVED", fields=(field,), locked=True))
    assert _single("blob_text_expand", blob_ref_field="Blob Ref").classify(row, node_id="read").require_runnable().digests == {_X}
    literal = _single("blob_csv_expand", blob_ref_field="Blob Ref").classify(row, node_id="read")
    assert not literal.entries
    assert literal.rejections[0].field == "Blob Ref"


@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        ("blob_text_expand", {"blob_ref_field": "Photo"}),
        ("llm", {"image_inputs": [{"field": "Photo", "format": "png"}]}),
    ],
)
def test_declared_header_spelling_reaches_preflight_after_scheduler_restore(plugin: str, options: dict[str, object]) -> None:
    field = FieldContract.inferred("photo", "Photo", _X)
    plan = _single(plugin, declared=frozenset({"Photo"}), **options)
    for value in (_X, "invalid"):
        row = PipelineRow({"photo": value}, SchemaContract(mode="OBSERVED", fields=(field,), locked=True))
        assert plan.classify(row, node_id="read") == DependencyManifest()


def test_declared_image_format_is_literal_and_all_slots_keep_their_references() -> None:
    fields = (FieldContract.inferred("photo", "photo", [_X]), FieldContract.inferred("mime", "Mime", "invalid"))
    row = PipelineRow({"photo": [_X, _Y], "mime": "invalid"}, SchemaContract(mode="OBSERVED", fields=fields, locked=True))
    specs = [{"field": "photo", "format_field": "Mime"}]
    plan = _single("llm", declared=frozenset({"photo", "Mime"}), image_inputs=specs)
    assert plan.classify(row, node_id="read").require_runnable().entries == (
        PayloadDependency(_X, "read", "photo", DependencyKind.IMAGE, 0),
        PayloadDependency(_Y, "read", "photo", DependencyKind.IMAGE, 1),
    )
    undeclared = _single("llm", image_inputs=specs)
    assert undeclared.classify(row, node_id="read").rejections[0].failure == DependencyFailure.UNMAPPED_IMAGE_MIME


def test_projected_input_uses_the_mapping_sources_header_policy() -> None:
    graph = ExecutionGraph()
    graph.add_node("input", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("rename", node_type=NodeType.TRANSFORM, plugin_name="field_mapper", renamed_input_fields={"Blob Ref": "doc"})
    graph.add_node(
        "read",
        node_type=NodeType.TRANSFORM,
        plugin_name="blob_json_expand",
        config={"blob_ref_field": "doc", "format": "json"},
        declared_input_fields=frozenset({"doc"}),
    )
    graph.add_edge("input", "rename", label="continue")
    graph.add_edge("rename", "read", label="continue")
    plan = PayloadDependencyPlan.from_graph(graph)
    field = FieldContract.inferred("blob_ref", "Blob Ref", _X)
    row = PipelineRow({"blob_ref": _X}, SchemaContract(mode="OBSERVED", fields=(field,), locked=True))
    assert plan.classify(row, node_id="rename").require_runnable().digests == {_X}


def test_rejected_image_preserves_the_slot_and_exact_prefix_the_consumer_can_read() -> None:
    plan = _single("llm", image_inputs=[{"field": "photos", "format": "png"}])
    rejected = plan.classify({"photos": [_X, "bad", _Y]}, node_id="read")
    assert rejected.entries == (PayloadDependency(_X, "read", "photos", DependencyKind.IMAGE, 0),)
    assert rejected.rejections[0].index == 1
    assert rejected.rejections[0].failure == DependencyFailure.INVALID_PAYLOAD_REF
    assert "bad" not in repr(rejected.rejections)


def test_unchecked_values_do_not_become_implicit_or_partial_read_authority() -> None:
    parts = [_PART, {"name": "text", "value": "ordinary", "blob_ref": _Y}]
    rejected = _single("web_scrape", method="POST", request_multipart_field="body").classify({"body": parts}, node_id="read")
    assert not rejected.entries
    assert rejected.rejections[0].index == 1
    independent = DependencyManifest.dynamic(_X, node_id="other", field="configured")
    assert independent.require_runnable().digests == {_X}


def test_dag_error_edge_is_separate_from_a_successful_fetch() -> None:
    graph = ExecutionGraph()
    graph.add_node("fetch", node_type=NodeType.TRANSFORM, plugin_name="blob_fetch")
    graph.add_node("errors", node_type=NodeType.SINK, plugin_name="json")
    graph.add_edge("fetch", "errors", label="failed", mode=RoutingMode.DIVERT)
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.classify({"blob_ref": _X}, node_id="fetch", route_label="failed") == DependencyManifest()
    assert plan.classify({"blob_ref": _X}, node_id="fetch", after_node=True).require_runnable().digests == {_X}


def test_compiled_options_are_frozen_even_when_configs_are_mutated() -> None:
    spec = {"field": "images", "format": "png"}
    plan = _single("llm", image_inputs=[spec])
    spec["field"] = "unrelated"
    assert plan.classify({"images": _X, "unrelated": _Y}, node_id="read").require_runnable().digests == {_X}


def test_declared_output_and_removed_fields_are_not_reads_of_the_input_row() -> None:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node(
        "map",
        node_type=NodeType.TRANSFORM,
        plugin_name="field_mapper",
        forwards_input_fields=True,
        declared_created_fields=frozenset({"fresh"}),
        removed_input_fields=frozenset({"old"}),
    )
    graph.add_edge("source", "map", label="continue")
    for key in ("old", "fresh", "kept"):
        graph.add_node(key, node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": key})
        graph.add_edge("map", key, label=key)
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.classify({"old": _Y, "fresh": _Y, "kept": _X}, node_id="source").require_runnable().digests == {_X}
    assert plan.classify({"fresh": _Y}, node_id="map", route_label="fresh").require_runnable().digests == {_Y}


def test_barrier_keys_resolve_the_actual_held_node() -> None:
    nested = _build_expand_outer_fork_inner()
    plan = PayloadDependencyPlan.from_graph(nested)
    assert plan.barrier_node_id("merge") == nested.get_coalesce_id_map()[CoalesceName("merge")]
    collector = nested.get_collector_id_map()[CollectorName("page_stitcher")]
    assert plan.barrier_node_id(collector_barrier_key("page_stitcher", "group-1")) == collector
    assert plan.barrier_node_id(collector_barrier_key("page_stitcher", "group-2")) == collector
    union = _build_fork_row_union_graph()
    union_plan = PayloadDependencyPlan.from_graph(union)
    assert union_plan.barrier_node_id("variant_union") == union.get_row_union_id_map()[RowUnionName("variant_union")]
    for key in (
        "",
        "page_stitcher",
        "variant_union",
        collector_barrier_key("another", "group-1"),
        collector_barrier_key("page_stitcher", ""),
    ):
        with pytest.raises(AuditIntegrityError):
            plan.barrier_node_id(key)


def test_aggregation_uses_the_graph_node_id_and_nonbarriers_refuse() -> None:
    graph = ExecutionGraph()
    graph.add_node("agg", node_type=NodeType.AGGREGATION, plugin_name="aggregate")
    graph.add_node("sink", node_type=NodeType.SINK, plugin_name="csv")
    graph.add_edge("agg", "sink", label="on_success")
    plan = PayloadDependencyPlan.from_graph(graph)
    assert plan.barrier_node_id("agg") == "agg"
    assert plan.classify({}, node_id="sink") == DependencyManifest()
    with pytest.raises(AuditIntegrityError):
        plan.barrier_node_id("sink")


def test_pdf_dispatch_depends_on_graph_identity() -> None:
    plan = _single("pdf_rasterize")
    assert plan.is_pdf("read")
    assert not plan.is_pdf("input")
    assert not _single("blob_fetch").is_pdf("read")
    with pytest.raises(AuditIntegrityError):
        plan.is_pdf("wrong")
