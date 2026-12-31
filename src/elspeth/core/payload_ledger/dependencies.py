"""Compile row-level payload reads from the execution DAG.

Each node has an input and an output projection. A known edge selects its
destination. Until the edge is decided, all reachable consumers contribute.
No lookup in this module reads a payload or grants permission to adopt one.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import get_type_hints

from elspeth.contracts.binary_documents import BINARY_DOCUMENT_FORMAT_BY_MIME
from elspeth.contracts.blobs import STORAGE_MIME_TYPES
from elspeth.contracts.call_data import MultipartPart, multipart_min_body_size
from elspeth.contracts.chat_parts import IMAGE_FORMATS
from elspeth.contracts.enums import NodeType, RoutingMode
from elspeth.contracts.errors import AuditIntegrityError, TransformSuccessReason
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import canonical_json, canonical_json_loads, is_lower_sha256_hex
from elspeth.contracts.payload_dependencies import (
    DependencyFailure,
    DependencyKind,
    DependencyManifest,
    DependencyRejection,
    PayloadDependency,
)
from elspeth.contracts.pdf_render import PDF_RENDER_FORMAT, PDFRenderReceiptData
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.types import CollectorName, NodeID
from elspeth.core.dag import ExecutionGraph, NodeInfo

type EnvelopeRow = PipelineRow | Mapping[str, object]
_MISSING = object()
_PDF_RECEIPT_FIELDS = frozenset(get_type_hints(PDFRenderReceiptData))


@dataclass(frozen=True, slots=True)
class _Column:
    name: str
    literal: bool
    declared: bool = False
    declared_string: bool = False

    def lookup(self, row: EnvelopeRow) -> object:
        return _lookup(row, self.name, literal=self.literal)


@dataclass(frozen=True, slots=True)
class _Field:
    ref: _Column
    mime: _Column | None = None
    required: bool = True


@dataclass(frozen=True, slots=True)
class _Read:
    node_id: str
    kind: DependencyKind
    fields: tuple[_Field, ...]
    limit: int | None = None
    missing: DependencyFailure = DependencyFailure.MISSING_FIELD
    invalid: DependencyFailure = DependencyFailure.INVALID_BLOB_REF

    def reject(self, field: str, failure: DependencyFailure, index: int | None = None, *, limit: int | None = None) -> DependencyRejection:
        return DependencyRejection(self.node_id, field, self.kind, failure, index, limit)


@dataclass(frozen=True, slots=True)
class _PdfOutput:
    number: str
    ref: str
    max_pages: int


@dataclass(frozen=True, slots=True)
class _Projection:
    inputs: tuple[_Read, ...]
    outputs: tuple[_Read, ...]
    routes: Mapping[str, tuple[_Read, ...]]
    source: Mapping[str, PayloadDependency] | None
    fetch: tuple[str, DependencyKind] | None
    pdf: _PdfOutput | None

    def __post_init__(self) -> None:
        freeze_fields(self, "routes", "source")


def _name(value: object) -> str:
    if type(value) is not str or not value:
        raise AuditIntegrityError("Expected a nonempty payload field in the execution graph")
    return value


def _limit(value: object) -> int:
    if type(value) is not int or value < 1:
        raise AuditIntegrityError("Invalid payload limit in the execution graph")
    return value


def _evidence_field(value: object, name: str) -> object:
    """Read a mandatory field without coercing malformed or incomplete evidence."""
    if (type(value) is not dict and type(value) is not MappingProxyType) or name not in value:
        raise AuditIntegrityError("Expected a recorded payload evidence field")
    return value[name]


def _option(info: NodeInfo, key: str, default: str) -> str:
    return _name(info.config[key]) if key in info.config and info.config[key] is not None else default


def _consumer(info: NodeInfo) -> tuple[_Read, ...]:
    if info.node_type is not NodeType.TRANSFORM:
        return ()

    def column(name: str, *, literal: bool = False) -> _Column:
        # Only the executor at this consumer can distinguish a routable absence
        # from a broken input guarantee. Carry that distinction through renames.
        # Present references still need protection, even if another input is absent.
        declared = name in info.declared_input_fields
        return _Column(
            name,
            literal=literal or declared or name in info.declared_read_fields,
            declared=declared,
            declared_string=declared and name in info.declared_string_input_fields,
        )

    name, cfg, node = info.plugin_name, info.config, info.node_id
    if name in {"blob_csv_expand", "blob_json_expand", "blob_text_expand", "pdf_rasterize", "aws_textract_inline_analysis"}:
        literal = name in ("blob_csv_expand", "blob_json_expand")
        if literal and "source" in cfg and cfg["source"] == "field":
            return ()
        mime = None
        if name == "blob_json_expand" and ("format" not in cfg or cfg["format"] is None):
            mime = _option(info, "content_type_field", "blob_content_type")
        field = _Field(
            column(_option(info, "blob_ref_field", "blob_ref"), literal=literal), column(mime, literal=True) if mime is not None else None
        )
        missing = DependencyFailure.MISSING_BLOB_REF_FIELD if name == "blob_csv_expand" else DependencyFailure.MISSING_FIELD
        invalid = DependencyFailure.INVALID_PAYLOAD_REF if name == "aws_textract_inline_analysis" else DependencyFailure.INVALID_BLOB_REF
        return (_Read(node, DependencyKind.SCALAR, (field,), missing=missing, invalid=invalid),)
    if name == "web_scrape" and "request_multipart_field" in cfg and cfg["request_multipart_field"] is not None:
        http = cfg["http"] if "http" in cfg else {}
        if type(http) not in (dict, MappingProxyType):
            raise AuditIntegrityError("Invalid HTTP body options in the execution graph")
        limit = _limit(http["max_request_body_bytes"]) if "max_request_body_bytes" in http else 1024 * 1024
        return (_Read(node, DependencyKind.MULTIPART, (_Field(column(_name(cfg["request_multipart_field"]), literal=True)),), limit=limit),)
    if name == "llm" and "image_inputs" in cfg and cfg["image_inputs"] is not None:
        specs = cfg["image_inputs"]
        if type(specs) not in (list, tuple) or not 1 <= len(specs) <= 20:
            raise AuditIntegrityError("Invalid image_inputs in the execution graph")
        fields = []
        for spec in specs:
            if type(spec) not in (dict, MappingProxyType) or "field" not in spec:
                raise AuditIntegrityError("Missing image input field in the execution graph")
            required = spec["required"] if "required" in spec else True
            format_field = spec["format_field"] if "format_field" in spec else None
            image_format = spec["format"] if "format" in spec else None
            if type(required) is not bool or (format_field is None) == (image_format is None):
                raise AuditIntegrityError("Invalid image dependency in the execution graph")
            if image_format is not None and (type(image_format) is not str or image_format not in IMAGE_FORMATS):
                raise AuditIntegrityError("Invalid image format in the execution graph")
            fields.append(_Field(column(_name(spec["field"])), column(_name(format_field)) if format_field is not None else None, required))
        maximum = _limit(cfg["max_images_per_call"]) if "max_images_per_call" in cfg else 20
        if maximum > 20 or len({f.ref.name for f in fields}) != len(fields):
            raise AuditIntegrityError("Invalid image input fields or count in the execution graph")
        return (_Read(node, DependencyKind.IMAGE, tuple(fields), limit=maximum),)
    return ()


def _produced(info: NodeInfo) -> tuple[_Read, ...]:
    if info.node_type is NodeType.TRANSFORM:
        if info.plugin_name == "blob_fetch":
            field = _option(info, "blob_ref_field", "blob_ref")
            return (_Read(info.node_id, DependencyKind.FETCH, (_Field(_Column(field, literal=True)),)),)
        if info.plugin_name == "pdf_rasterize":
            field = _option(info, "page_blob_ref_field", "page_blob_ref")
            return (_Read(info.node_id, DependencyKind.PDF, (_Field(_Column(field, literal=True)),)),)
    return ()


def _source(info: NodeInfo) -> Mapping[str, PayloadDependency] | None:
    if info.node_type is not NodeType.SOURCE:
        return None
    if info.plugin_name != "blob_rows":
        return {}
    blobs = info.config["blobs"] if "blobs" in info.config else None
    if (type(blobs) is not list and type(blobs) is not tuple) or not 1 <= len(blobs) <= 1000:
        raise AuditIntegrityError("Missing blob_rows descriptors")
    refs: dict[str, PayloadDependency] = {}
    for i, blob in enumerate(blobs):
        if type(blob) not in (dict, MappingProxyType) or set(blob) != {"blob_id", "payload_ref", "filename", "mime_type", "size_bytes"}:
            raise AuditIntegrityError("Unexpected blob_rows descriptor shape")
        key = _name(blob["blob_id"]).lower()
        digest = _name(blob["payload_ref"])
        size = blob["size_bytes"]
        if (
            re.fullmatch("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", key) is None
            or not is_lower_sha256_hex(digest)
            or len(_name(blob["filename"])) > 512
            or _name(blob["mime_type"]) not in STORAGE_MIME_TYPES
            or type(size) is not int
            or not 0 <= size <= 2**53 - 1
        ):
            raise AuditIntegrityError("Invalid blob_rows descriptor")
        refs[key] = PayloadDependency(digest, info.node_id, "blobs.payload_ref", DependencyKind.SOURCE, i)
    if len(refs) != len(blobs) or len({r.sha256 for r in refs.values()}) != len(blobs):
        raise AuditIntegrityError("Duplicate blob_rows descriptors")
    return refs


def _before(info: NodeInfo, reads: tuple[_Read, ...], produced: tuple[_Read, ...]) -> tuple[_Read, ...]:
    """Carry a need back to the field that can actually supply its value."""
    if info.node_type not in (NodeType.TRANSFORM, NodeType.AGGREGATION, NodeType.COLLECTOR):
        return reads
    reverse = {out: source for source, out in info.renamed_input_fields.items()}
    reverse.update(info.carried_output_sources)
    blocked = set(info.declared_created_fields | info.declared_output_fields | info.removed_input_fields)
    blocked.update(info.renamed_input_fields)
    blocked.update(field.ref.name for read in produced for field in read.fields)
    closed = info.output_schema_config.closed_field_names() if info.output_schema_config is not None else None

    def origin(column: _Column) -> _Column | None:
        name = column.name
        if name in reverse:
            source = reverse[name]
            # A field mapper may read an original header to create a canonical
            # output. Apply its lookup policy on the input side of the rename.
            if info.plugin_name == "field_mapper":
                return replace(column, name=source, literal=source in info.declared_read_fields or source in info.declared_input_fields)
            return replace(column, name=source)
        if name in blocked or (closed is not None and name not in closed):
            return None
        return column

    previous = []
    for read in reads:
        fields = tuple(
            replace(f, ref=ref, mime=origin(f.mime) if f.mime is not None else None)
            for f in read.fields
            if (ref := origin(f.ref)) is not None
        )
        if fields:
            previous.append(replace(read, fields=fields))
    return tuple(previous)


@dataclass(frozen=True, slots=True)
class PayloadDependencyPlan:
    """Immutable snapshot compiled once from the configured graph, before work starts."""

    _nodes: Mapping[str, _Projection]
    _barriers: Mapping[str, str]
    _collectors: Mapping[CollectorName, NodeID]
    _steps: Mapping[NodeID, int]

    def __post_init__(self) -> None:
        freeze_fields(self, "_nodes", "_barriers", "_collectors", "_steps")

    @classmethod
    def from_graph(cls, graph: ExecutionGraph) -> PayloadDependencyPlan:
        nodes: dict[str, _Projection] = {}
        barriers: dict[str, str] = {}
        for node in reversed(graph.topological_order()):
            info = graph.get_node_info(node)
            if info.node_type is NodeType.AGGREGATION:
                barriers[node] = node
            produced = _produced(info)
            routes: dict[str, tuple[_Read, ...]] = {}
            reachable: dict[_Read, None] = {}
            for edge in graph.get_outgoing_edges(node):
                downstream = nodes[edge.to_node].inputs
                if edge.label in routes:
                    raise AuditIntegrityError("Ambiguous payload route in the execution graph")
                if edge.mode is RoutingMode.DIVERT:
                    routes[edge.label] = downstream
                else:
                    routes[edge.label] = produced + downstream
                    reachable.update(dict.fromkeys(downstream))
            following = tuple(reachable)
            inputs = _consumer(info) + _before(info, following, produced)
            fetch = None
            pdf = None
            if info.node_type is NodeType.TRANSFORM:
                if info.plugin_name == "blob_fetch":
                    fetch = ("fetch_payload_hash", DependencyKind.FETCH)
                elif info.plugin_name == "web_scrape":
                    fetch = ("fetch_response_processed_hash", DependencyKind.PROCESSED)
                elif info.plugin_name == "pdf_rasterize":
                    pdf = _PdfOutput(
                        _option(info, "page_number_field", "page_number"),
                        _option(info, "page_blob_ref_field", "page_blob_ref"),
                        _limit(info.config["max_pages"]) if "max_pages" in info.config else 200,
                    )
            nodes[node] = _Projection(inputs, produced + following, routes, _source(info), fetch, pdf)
        for name, target in (*graph.get_coalesce_id_map().items(), *graph.get_row_union_id_map().items()):
            if name in barriers or target not in nodes:
                raise AuditIntegrityError("Ambiguous or missing payload barrier node")
            barriers[name] = target
        return cls(nodes, barriers, graph.get_collector_id_map(), graph.get_node_step_map())

    def producer_at(self, step: int) -> str:
        producers = [node for node, position in self._steps.items() if position == step]
        if type(step) is not int or step < 1 or len(producers) != 1:
            raise AuditIntegrityError("Token lacks an unambiguous producer step")
        return producers[0]

    def _node(self, node_id: str) -> _Projection:
        if type(node_id) is not str or node_id not in self._nodes:
            raise AuditIntegrityError("Unknown payload dependency node")
        return self._nodes[node_id]

    def barrier_node_id(self, barrier_key: str) -> str:
        """Resolve where the token was held, which can differ from its claim cursor."""
        if type(barrier_key) is not str or not barrier_key:
            raise AuditIntegrityError("Expected a payload barrier key")
        if barrier_key in self._barriers:
            return self._barriers[barrier_key]
        # The scheduler itself imports the runtime publication service.
        from elspeth.core.landscape.scheduler.work_items import parse_collector_barrier_key

        name, _ = parse_collector_barrier_key(barrier_key)
        if name not in self._collectors:
            raise AuditIntegrityError("Unknown payload collector")
        return self._collectors[name]

    def is_pdf(self, node_id: str) -> bool:
        """Only configured PDF renderers declare PDF call receipts."""
        return self._node(node_id).pdf is not None

    def reading_step(self, node_id: str | None) -> str | None:
        """The node, if its own declared reads are in the envelopes that lead to it."""
        if node_id is None or all(read.node_id != node_id for read in self._node(node_id).inputs):
            return None
        return node_id

    def source_dependencies(self, source_node_id: str) -> DependencyManifest:
        """blob_rows checks every configured payload before emitting its first row."""
        source = self._node(source_node_id).source
        if source is None:
            raise AuditIntegrityError("Expected a source node for payload dependencies")
        return DependencyManifest(tuple(source.values()))

    def fetch_dependencies(self, node_id: str, reason: TransformSuccessReason) -> DependencyManifest:
        """Extract the stored output from a fetch's typed enrichment evidence."""
        fetch = self._node(node_id).fetch
        if fetch is None:
            return DependencyManifest()
        return self._fetch_manifest(node_id, fetch, reason)

    def fetch_dependencies_from_json(self, node_id: str, reason_json: str | None) -> DependencyManifest:
        """Check the exact serialized success reason before declaring a fetch output."""
        fetch = self._node(node_id).fetch
        if fetch is None:
            return DependencyManifest()
        if type(reason_json) is not str:
            raise AuditIntegrityError("Missing serialized fetch evidence")
        try:
            reason: object = canonical_json_loads(reason_json)
            canonical = canonical_json(reason)
        except (ValueError, RecursionError) as exc:
            raise AuditIntegrityError("Invalid serialized fetch evidence") from exc
        if canonical != reason_json:
            raise AuditIntegrityError("Expected canonical fetch evidence")
        return self._fetch_manifest(node_id, fetch, reason)

    @staticmethod
    def _fetch_manifest(node_id: str, fetch: tuple[str, DependencyKind], reason: object) -> DependencyManifest:
        field, kind = fetch
        if _evidence_field(reason, "action") != "enriched":
            raise AuditIntegrityError("Expected fetch enrichment evidence")
        ref = _evidence_field(_evidence_field(reason, "metadata"), field)
        if type(ref) is not str or not is_lower_sha256_hex(ref):
            raise AuditIntegrityError("Missing or invalid fetch output ref")
        return DependencyManifest((PayloadDependency(ref, node_id, field, kind),))

    def pdf_dependencies(self, node_id: str, receipt: PDFRenderReceiptData) -> DependencyManifest:
        """Bind page refs to the typed worker receipt and its emitted rows.

        The replay reader still checks the call, node status and request, and
        the renderer checks archived bytes, dimensions and output contracts.
        """
        pdf = self._node(node_id).pdf
        if pdf is None or type(receipt) is not dict or set(receipt) != _PDF_RECEIPT_FIELDS:
            raise AuditIntegrityError("Missing typed PDF render receipt")
        identity = receipt["renderer_identity"]
        outcome = receipt["outcome_kind"]
        rows, pages, count = receipt["rows"], receipt["rendered"], receipt["page_count"]
        if (
            receipt["format"] != PDF_RENDER_FORMAT
            or type(identity) is not str
            or not is_lower_sha256_hex(identity)
            or outcome not in ("rasterized", "document_refusal", "timeout")
            or type(rows) is not list
            or type(pages) is not list
            or type(receipt["refused"]) is not list
            or (outcome != "rasterized" and pages)
            or (outcome == "rasterized" and (type(count) is not int or not 0 <= count <= pdf.max_pages))
        ):
            raise AuditIntegrityError("Invalid PDF render receipt")
        if receipt["result_status"] == "error":
            error = _evidence_field(receipt["error_reason"], "reason")
            if (
                rows
                or type(error) is not str
                or any(type(page) is not dict or "page_ref" not in page or page["page_ref"] is not None for page in pages)
            ):
                raise AuditIntegrityError("Refused PDF render has inconsistent outputs")
            return DependencyManifest()
        action = _evidence_field(receipt["success_reason"], "action")
        if (
            receipt["result_status"] != "success"
            or outcome != "rasterized"
            or not rows
            or len(rows) != len(pages)
            or type(action) is not str
            or type(count) is not int
        ):
            raise AuditIntegrityError("PDF render has inconsistent outputs")
        by_number: dict[int, str] = {}
        for row in rows:
            number = _evidence_field(row, pdf.number)
            ref = _evidence_field(row, pdf.ref)
            if (
                type(number) is not int
                or not 1 <= number <= count
                or number in by_number
                or type(ref) is not str
                or not is_lower_sha256_hex(ref)
            ):
                raise AuditIntegrityError("Invalid PDF output page")
            by_number[number] = ref
        entries = []
        for i, page in enumerate(pages):
            if type(page) is not dict or "page_number" not in page or "page_ref" not in page:
                raise AuditIntegrityError("Malformed PDF rendered page")
            position, digest = page["page_number"], page["page_ref"]
            if type(position) is not int or type(digest) is not str or position not in by_number or by_number.pop(position) != digest:
                raise AuditIntegrityError("PDF receipt differs from output page")
            entries.append(PayloadDependency(digest, node_id, "rendered.page_ref", DependencyKind.PDF, i))
        return DependencyManifest(tuple(entries))

    def classify(self, row: EnvelopeRow, *, node_id: str, route_label: str | None = None, after_node: bool = False) -> DependencyManifest:
        """Classify the input at node_id, or its output on an optionally decided edge."""
        node = self._node(node_id)
        if not isinstance(row, PipelineRow) and type(row) not in (dict, MappingProxyType):
            raise AuditIntegrityError("Expected a row in payload dependency evidence")
        if route_label is not None:
            if type(route_label) is not str or route_label not in node.routes:
                raise AuditIntegrityError("Unknown payload dependency route")
            reads = node.routes[route_label]
        else:
            reads = node.outputs if after_node else node.inputs
        entries: list[PayloadDependency] = []
        failures: list[DependencyRejection] = []
        if node.source:
            key = _lookup(row, "blob_id", literal=True)
            ref = _lookup(row, "blob_ref", literal=True)
            if type(key) is not str or key not in node.source or type(ref) is not str or node.source[key].sha256 != ref:
                failures.append(DependencyRejection(node_id, "blob_ref", DependencyKind.SOURCE, DependencyFailure.SOURCE_MISMATCH))
            else:
                entries.append(node.source[key])
        for read in reads:
            if read.kind is DependencyKind.IMAGE:
                _images(row, read, entries, failures)
            elif read.kind is DependencyKind.MULTIPART:
                _multipart(row, read, entries, failures)
            else:
                _scalar(row, read, entries, failures)
        return DependencyManifest(tuple(dict.fromkeys(entries)), tuple(dict.fromkeys(failures)))


def _lookup(row: EnvelopeRow, field: str, *, literal: bool = False) -> object:
    if literal and isinstance(row, PipelineRow):
        return row.carried_value(field) if row.carries(field) else _MISSING
    return row[field] if field in row else _MISSING


def _scalar(row: EnvelopeRow, read: _Read, entries: list[PayloadDependency], failures: list[DependencyRejection]) -> None:
    field = read.fields[0]
    ref = field.ref.lookup(row)
    if ref is _MISSING:
        if not field.ref.declared:
            failures.append(read.reject(field.ref.name, read.missing))
    elif type(ref) is not str:
        # A string-consuming plugin returns a typed row error before attempting
        # any payload read. Output and undeclared fields have no such contract.
        if not field.ref.declared_string:
            failures.append(read.reject(field.ref.name, DependencyFailure.NON_STRING_REF))
    elif not is_lower_sha256_hex(ref):
        failures.append(read.reject(field.ref.name, read.invalid))
    else:
        if field.mime is not None:
            # blob_json_expand resolves the format before it retrieves the payload.
            mime = field.mime.lookup(row)
            defer_to_preflight = (mime is _MISSING and field.mime.declared) or (type(mime) is not str and field.mime.declared_string)
            if not defer_to_preflight and (
                type(mime) is not str
                or mime.split(";", 1)[0].strip().lower()
                not in (
                    "application/json",
                    "application/jsonl",
                    "application/x-ndjson",
                    "text/jsonl",
                )
            ):
                failures.append(read.reject(field.mime.name, DependencyFailure.UNSUPPORTED_CONTENT_TYPE))
                return
        entries.append(PayloadDependency(ref, read.node_id, field.ref.name, read.kind))


def _multipart(row: EnvelopeRow, read: _Read, entries: list[PayloadDependency], failures: list[DependencyRejection]) -> None:
    column = read.fields[0].ref
    field = column.name
    raw = column.lookup(row)
    if raw is _MISSING:
        if not column.declared:
            failures.append(read.reject(field, DependencyFailure.MISSING_FIELD))
        return
    if (type(raw) is not list and type(raw) is not tuple) or not 1 <= len(raw) <= 256:
        failures.append(read.reject(field, DependencyFailure.INVALID_MULTIPART))
        return
    parts = []
    for i, part in enumerate(raw):
        if type(part) not in (dict, MappingProxyType) or set(part) not in (
            {"name", "value"},
            {"name", "blob_ref", "filename", "content_type"},
        ):
            failures.append(read.reject(field, DependencyFailure.INVALID_MULTIPART, i))
            return
        try:
            parts.append(MultipartPart(**part))
        except ValueError:
            failures.append(read.reject(field, DependencyFailure.INVALID_MULTIPART, i))
            return
    assert read.limit is not None
    try:
        multipart_min_body_size(tuple(parts), max_body_bytes=read.limit)
    except ValueError:
        failures.append(read.reject(field, DependencyFailure.BODY_TOO_LARGE, limit=read.limit))
        return
    # The entire wrapper and framing must pass before the first file can be read.
    entries.extend(PayloadDependency(p.blob_ref, read.node_id, field, read.kind, i) for i, p in enumerate(parts) if p.blob_ref is not None)


def _images(row: EnvelopeRow, read: _Read, entries: list[PayloadDependency], failures: list[DependencyRejection]) -> None:
    assert read.limit is not None
    pending: list[tuple[str, int | None, object]] = []
    for field in read.fields:
        raw = field.ref.lookup(row)
        if raw is _MISSING or raw is None:
            if not field.required or (raw is _MISSING and field.ref.declared):
                continue
            failures.append(read.reject(field.ref.name, DependencyFailure.MISSING_FIELD))
            return
        if type(raw) in (list, tuple) and not raw:
            if not field.required:
                continue
            failures.append(read.reject(field.ref.name, DependencyFailure.EMPTY_IMAGE_LIST))
            return
        if field.mime is not None:
            mime = field.mime.lookup(row)
            if (mime is _MISSING and not field.mime.declared) or mime is None:
                failures.append(read.reject(field.mime.name, DependencyFailure.MISSING_FIELD))
                return
            if mime is not _MISSING and (
                type(mime) is not str
                or mime not in BINARY_DOCUMENT_FORMAT_BY_MIME
                or BINARY_DOCUMENT_FORMAT_BY_MIME[mime] not in IMAGE_FORMATS
            ):
                failures.append(read.reject(field.mime.name, DependencyFailure.UNMAPPED_IMAGE_MIME))
                return
        refs = enumerate(raw) if type(raw) is list or type(raw) is tuple else ((None, raw),)
        for index, value in refs:
            if len(pending) == read.limit:
                failures.append(read.reject(field.ref.name, DependencyFailure.TOO_MANY_IMAGES, index, limit=read.limit))
                return
            pending.append((field.ref.name, index, value))
    # Resolution starts only after the full call's presence, MIME and count checks.
    for name, index, ref in pending:
        if type(ref) is not str:
            failures.append(read.reject(name, DependencyFailure.NON_STRING_REF, index))
            return
        if not is_lower_sha256_hex(ref):
            failures.append(read.reject(name, DependencyFailure.INVALID_PAYLOAD_REF, index))
            return
        entries.append(PayloadDependency(ref, read.node_id, name, read.kind, index))
