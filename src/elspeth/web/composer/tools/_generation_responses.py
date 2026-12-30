"""Producer-owned generation response shapes, before disclosure policy."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Annotated, Literal, ReadOnly, Required, Self, TypedDict, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    ModelWrapValidatorHandler,
    PlainSerializer,
    PlainValidator,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    ValidationError,
    ValidationInfo,
    model_serializer,
    model_validator,
)

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistanceExample, admit_composer_hint
from elspeth.web.composer._response_json import encode_response_json, parse_frozen_response_json, parse_response_json
from elspeth.web.composer.response_contracts import SelectedResponseContract
from elspeth.web.composer.state import NodeType


def _sequence(value: object, info: ValidationInfo) -> tuple[object, ...]:
    if info.context == "owned-response" and type(value) is not tuple:
        raise FrameworkBugError("Corrupt owned response sequence")
    if type(value) not in (list, tuple):
        raise FrameworkBugError("Expected response sequence")
    return tuple(cast(list[object] | tuple[object, ...], value))


def _mapping(value: object) -> dict[str, object]:
    if type(value) not in (dict, MappingProxyType):
        raise FrameworkBugError("Expected response mapping")
    mapping = cast(Mapping[object, object], value)
    if any(type(key) is not str for key in mapping):
        raise FrameworkBugError("Expected response mapping")
    return {cast(str, key): item for key, item in mapping.items()}


type Strings = Annotated[tuple[str, ...], BeforeValidator(_sequence)]
type ComposerHints = Annotated[
    tuple[ComposerHint, ...], BeforeValidator(lambda value, info: tuple(admit_composer_hint(item) for item in _sequence(value, info)))
]
type Integers = Annotated[tuple[int, ...], BeforeValidator(_sequence)]


class _ResponseRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, revalidate_instances="always", populate_by_name=False)
    _wire_order: tuple[str, ...] = PrivateAttr(default=())

    @model_validator(mode="wrap")
    @classmethod
    def _admit_record(cls, value: object, handler: ModelWrapValidatorHandler[Self], info: ValidationInfo) -> Self:
        if type(value) is cls:
            order = value._wire_order
        else:
            if info.context == "owned-response":
                raise FrameworkBugError("Corrupt owned response record")
            value = _mapping(value)
            order = tuple(value)
        admitted = handler(value)
        # Order is serialization metadata only: the selected model still admits
        # every field, and only fields actually supplied may enter the wire.
        fields = {cls.model_fields[name].alias or name for name in admitted.model_fields_set}
        if set(order) != fields or len(order) != len(fields):
            raise FrameworkBugError("Invalid response field order")
        admitted._wire_order = order
        return admitted

    @model_serializer(mode="wrap")
    def _encode_record(self, handler: SerializerFunctionWrapHandler) -> dict[str, JsonValue]:
        encoded = handler(self)
        return {key: encoded[key] for key in self._wire_order}


class ChangeSet(_ResponseRecord):
    added: Strings
    removed: Strings
    modified: Strings


class MissingBaselineResponse(_ResponseRecord):
    error: Literal["No comparison baseline is available."]
    error_code: Literal["diff_baseline_unavailable"]


class DiffResponse(_ResponseRecord):
    from_version: int
    baseline_kind: Literal["request_start", "last_validated"] | None = None
    sources_changed: bool
    metadata_changed: bool
    nodes: ChangeSet
    edges: ChangeSet
    outputs: ChangeSet
    sources: ChangeSet | None = None
    order_changed: Annotated[tuple[Literal["sources", "nodes", "edges", "outputs"], ...], BeforeValidator(_sequence)] | None = None
    warnings_introduced: Strings
    warnings_resolved: Strings
    total_changes: int

    @model_validator(mode="after")
    def _sources_presence(self) -> Self:
        if ("sources" in self.model_fields_set) != self.sources_changed or ("sources" in self.model_fields_set and self.sources is None):
            raise FrameworkBugError("Invalid source diff presence")
        order = self.order_changed or ()
        if ("order_changed" in self.model_fields_set and not order) or len(set(order)) != len(order) or self.total_changes < len(order):
            raise FrameworkBugError("Invalid order diff presence")
        return self


class ExplanationResponse(_ResponseRecord):
    error_text: str
    explanation: str
    suggested_fix: str
    error_code: str | None = None

    @model_validator(mode="after")
    def _code_presence(self) -> Self:
        if "error_code" in self.model_fields_set and self.error_code is None:
            raise FrameworkBugError("Explicit null explanation code")
        return self


def _example(value: object, info: ValidationInfo) -> PluginAssistanceExample:
    title: object
    before: object
    after: object
    if type(value) is PluginAssistanceExample:
        title, before, after = value.title, value.before, value.after
        parse_frozen_response_json(before, label="Cached assistance example before")
        parse_frozen_response_json(after, label="Cached assistance example after")
    else:
        if info.context == "owned-response":
            raise FrameworkBugError("Corrupt owned assistance example")
        raw = _mapping(value)
        if raw.keys() != {"title", "before", "after"}:
            raise FrameworkBugError("Malformed assistance example")
        title, before, after = raw["title"], raw["before"], raw["after"]
    if type(title) is not str:
        raise FrameworkBugError("Malformed assistance title")
    parsed_before = (
        None
        if before is None
        else {key: parse_response_json(item, label="Assistance example before") for key, item in _mapping(before).items()}
    )
    parsed_after = (
        None
        if after is None
        else {key: parse_response_json(item, label="Assistance example after") for key, item in _mapping(after).items()}
    )
    return PluginAssistanceExample(title=title, before=parsed_before, after=parsed_after)


class _PluginAssistanceExamplePayload(TypedDict):
    title: str
    # Open plugin config; the selected response contract admits the JSON leaves.
    before: dict[str, object] | None
    after: dict[str, object] | None


def _encode_example_side(example: PluginAssistanceExample, side: Literal["before", "after"]) -> dict[str, object] | None:
    """Recheck one frozen side of an example and write it out as fresh JSON."""
    label = f"Cached assistance example {side}"
    admitted = parse_frozen_response_json(example.before if side == "before" else example.after, label=label)
    if admitted is None:
        return None
    if not isinstance(admitted, Mapping):
        raise FrameworkBugError(f"{label} is neither an object nor null")
    return {key: encode_response_json(item) for key, item in admitted.items()}


def _encode_example(value: PluginAssistanceExample) -> _PluginAssistanceExamplePayload:
    return {
        "title": value.title,
        "before": _encode_example_side(value, "before"),
        "after": _encode_example_side(value, "after"),
    }


type AssistanceExample = Annotated[
    PluginAssistanceExample, PlainValidator(_example), PlainSerializer(_encode_example, return_type=JsonValue)
]


class AssistanceResponse(_ResponseRecord):
    plugin_type: Literal["source", "transform", "sink"]
    plugin_name: str
    issue_code: str | None
    summary: str | None
    suggested_fixes: Strings
    examples: Annotated[tuple[AssistanceExample, ...], BeforeValidator(_sequence)]
    composer_hints: ComposerHints


class ModelListResponse(_ResponseRecord):
    models: Strings
    count: int = Field(ge=0)
    truncated: bool


class ModelProvidersResponse(_ResponseRecord):
    providers: Annotated[dict[str, int], BeforeValidator(_mapping)]
    total_models: int = Field(ge=0)
    hint: str


class PreviewError(_ResponseRecord):
    component: Literal["pipeline"]
    message: str
    severity: Literal["high"]
    error_code: Literal["runtime_preflight_not_run"]


class PreviewEdgeContract(_ResponseRecord):
    from_id: str = Field(alias="from")
    to_id: str = Field(alias="to")
    producer_guarantees: Strings
    consumer_requires: Strings
    missing_fields: Strings
    satisfied: bool


class ProofEvidencePayload(TypedDict, total=False):
    """What one proof diagnostic points at; :class:`ProofEvidence` admits the same keys.

    A key is left out when it does not apply. A builder writes lists; the proof
    outcome holds them frozen, as tuples.
    """

    source: Required[ReadOnly[Literal["blob", "pipeline"]]]
    blob_id: ReadOnly[str]
    source_name: ReadOnly[str]
    node_id: ReadOnly[str]
    output_name: ReadOnly[str]
    node_type: ReadOnly[str]
    plugin: ReadOnly[str | None]
    field: ReadOnly[str | None]
    fields: ReadOnly[Sequence[str]]
    declared_type: ReadOnly[str]
    observed_type: ReadOnly[str]
    inferred_sample_type: ReadOnly[str]
    source_runtime_type: ReadOnly[str]
    source_schema_mode: ReadOnly[str]
    source_plugin: ReadOnly[str]
    error_class: ReadOnly[str]
    observed_header_count: ReadOnly[int]
    observed_headers_redacted: ReadOnly[bool]
    declared_required_fields: ReadOnly[Sequence[str]]
    missing_column_count: ReadOnly[int]
    observed_column_count: ReadOnly[int]
    observed_columns_redacted: ReadOnly[bool]
    sample_row_index: ReadOnly[int]
    url_candidate_count: ReadOnly[int]
    duplicate_header_class_count: ReadOnly[int]
    duplicate_header_column_count: ReadOnly[int]
    duplicate_header_positions: ReadOnly[Sequence[int]]
    header_values_redacted: ReadOnly[bool]
    blob_source_count: ReadOnly[int]
    max_blob_sources: ReadOnly[int]
    max_declared_input_type_checks: ReadOnly[int]
    selected_record_count: ReadOnly[int]
    sample_extra_record_count: ReadOnly[int]
    all_rows_inspected: ReadOnly[bool]


class ProofDiagnosticPayload(TypedDict):
    """One finding of the source proof, as its detector builds it and the preview answers it."""

    code: ReadOnly[str]
    severity: ReadOnly[Literal["blocking", "warning", "info"]]
    message: ReadOnly[str]
    suggested_repair: ReadOnly[str | None]
    evidence_locator: ReadOnly[ProofEvidencePayload]


class StructuralCheckPayload(TypedDict):
    """One failing tolerant-preflight check projected into the preview block."""

    name: str
    detail: str
    outcome_code: str | None
    affected_nodes: list[str]


class StructuralErrorPayload(TypedDict):
    """One error of the tolerant preflight, with the fields of the validation error."""

    component_id: str | None
    component_type: str | None
    message: str
    suggestion: str | None
    error_code: str | None


class StructuralPreviewPayload(TypedDict):
    """The additive ``data["structural_preview"]`` payload (elspeth-229e9e8195)."""

    is_valid: bool
    confidence: Literal["equivalent", "provisional"]
    masking_applied: bool
    failing_checks: list[StructuralCheckPayload]
    errors: list[StructuralErrorPayload]
    note: str


class ProofEvidence(_ResponseRecord):
    source: Literal["blob", "pipeline"]
    blob_id: str | None = None
    source_name: str | None = None
    node_id: str | None = None
    output_name: str | None = None
    node_type: str | None = None
    plugin: str | None = None
    field: str | None = None
    fields: Strings | None = None
    declared_type: str | None = None
    observed_type: str | None = None
    inferred_sample_type: str | None = None
    source_runtime_type: str | None = None
    source_schema_mode: str | None = None
    source_plugin: str | None = None
    error_class: str | None = None
    observed_header_count: int | None = None
    observed_headers_redacted: bool | None = None
    declared_required_fields: Strings | None = None
    missing_column_count: int | None = None
    observed_column_count: int | None = None
    observed_columns_redacted: bool | None = None
    sample_row_index: int | None = None
    url_candidate_count: int | None = Field(default=None, ge=0)
    duplicate_header_class_count: int | None = None
    duplicate_header_column_count: int | None = None
    duplicate_header_positions: Integers | None = None
    header_values_redacted: bool | None = None
    blob_source_count: int | None = None
    max_blob_sources: int | None = None
    max_declared_input_type_checks: int | None = None
    selected_record_count: int | None = Field(default=None, ge=0)
    sample_extra_record_count: int | None = Field(default=None, ge=0)
    all_rows_inspected: bool | None = None

    @model_validator(mode="after")
    def _evidence_presence(self) -> Self:
        if self.source == "pipeline":
            pipeline_evidence_shapes = (
                {"source", "blob_source_count", "max_blob_sources"},
                {"source", "max_declared_input_type_checks"},
            )
            if self.model_fields_set not in pipeline_evidence_shapes:
                raise FrameworkBugError("Invalid pipeline proof evidence")
        elif self.blob_id is None or self.source_name is None:
            raise FrameworkBugError("Missing blob proof attribution")
        for name in self.model_fields_set - {"field", "plugin"}:
            if self.__dict__[name] is None:
                raise FrameworkBugError("Unexpected null proof evidence")
        return self


class ProofDiagnostic(_ResponseRecord):
    code: str
    severity: Literal["blocking", "warning", "info"]
    message: str
    suggested_repair: str | None
    evidence_locator: ProofEvidence

    def to_payload(self) -> ProofDiagnosticPayload:
        """Return the admitted diagnostic in the form its detector built."""
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "suggested_repair": self.suggested_repair,
            # Admitted above field by field; the dump leaves out what was not supplied.
            "evidence_locator": cast(ProofEvidencePayload, self.evidence_locator.model_dump()),
        }


class PreviewSource(_ResponseRecord):
    plugin: str
    on_success: str | None
    has_schema_config: bool


class PreviewNode(_ResponseRecord):
    id: str
    node_type: NodeType
    plugin: str | None


class PreviewOutput(_ResponseRecord):
    name: str
    plugin: str


class StructuralCheck(_ResponseRecord):
    name: str
    detail: str
    outcome_code: str | None
    affected_nodes: Strings


class StructuralError(_ResponseRecord):
    component_id: str | None
    component_type: str | None
    message: str
    suggestion: str | None
    error_code: str | None


class StructuralPreview(_ResponseRecord):
    is_valid: bool
    confidence: Literal["equivalent", "provisional"]
    masking_applied: bool
    failing_checks: Annotated[tuple[StructuralCheck, ...], BeforeValidator(_sequence)]
    errors: Annotated[tuple[StructuralError, ...], BeforeValidator(_sequence)]
    note: str


class PreviewResponse(_ResponseRecord):
    preview_is_valid: bool
    preview_errors: Annotated[tuple[PreviewError, ...], BeforeValidator(_sequence)]
    edge_contracts: Annotated[tuple[PreviewEdgeContract, ...], BeforeValidator(_sequence)]
    proof_diagnostics: Annotated[tuple[ProofDiagnostic, ...], BeforeValidator(_sequence)]
    sources: Annotated[dict[str, PreviewSource], BeforeValidator(_mapping)]
    node_count: int = Field(ge=0)
    output_count: int = Field(ge=0)
    nodes: Annotated[tuple[PreviewNode, ...], BeforeValidator(_sequence)]
    outputs: Annotated[tuple[PreviewOutput, ...], BeforeValidator(_sequence)]
    structural_preview: StructuralPreview | None = None

    @model_validator(mode="after")
    def _structural_presence(self) -> Self:
        if "structural_preview" in self.model_fields_set and self.structural_preview is None:
            raise FrameworkBugError("Explicit null structural preview")
        return self


def _admit[ResponseT: _ResponseRecord](model: type[ResponseT], value: object) -> ResponseT:
    try:
        return model.model_validate(value, context="owned-response" if type(value) is model else None)
    except (ValidationError, ValueError, TypeError) as exc:
        raise FrameworkBugError("Malformed generation discovery response") from exc


def _encode(value: _ResponseRecord) -> JsonValue:
    return cast(JsonValue, value.model_dump(mode="json", by_alias=True))


def _admit_diff(value: object) -> DiffResponse:
    return _admit(DiffResponse, value)


def _admit_explanation(value: object) -> ExplanationResponse:
    return _admit(ExplanationResponse, value)


def _admit_assistance(value: object) -> AssistanceResponse:
    return _admit(AssistanceResponse, value)


def _admit_models(value: object) -> ModelListResponse | ModelProvidersResponse:
    if type(value) is ModelListResponse or (isinstance(value, Mapping) and "models" in value):
        return _admit(ModelListResponse, value)
    return _admit(ModelProvidersResponse, value)


def _admit_preview(value: object) -> PreviewResponse:
    return _admit(PreviewResponse, value)


MISSING_BASELINE_RESPONSE_CONTRACT: SelectedResponseContract[MissingBaselineResponse] = SelectedResponseContract(
    lambda value: _admit(MissingBaselineResponse, value), _encode
)
DIFF_PIPELINE_RESPONSE_CONTRACT: SelectedResponseContract[DiffResponse] = SelectedResponseContract(_admit_diff, _encode)
EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT: SelectedResponseContract[ExplanationResponse] = SelectedResponseContract(
    _admit_explanation, _encode
)
PLUGIN_ASSISTANCE_RESPONSE_CONTRACT: SelectedResponseContract[AssistanceResponse] = SelectedResponseContract(_admit_assistance, _encode)
LIST_MODELS_RESPONSE_CONTRACT: SelectedResponseContract[ModelListResponse | ModelProvidersResponse] = SelectedResponseContract(
    _admit_models, _encode
)
PREVIEW_PIPELINE_RESPONSE_CONTRACT: SelectedResponseContract[PreviewResponse] = SelectedResponseContract(_admit_preview, _encode)
