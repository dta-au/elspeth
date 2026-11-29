"""Azure AI Search index sink plugin.

Writes pipeline rows as documents into an existing Azure AI Search index, with
the index field names the azure_ai_search retrieval transform reads, so an
index pipeline and a query pipeline work together on Azure.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, NotRequired, Self, TypedDict

from pydantic import BaseModel, Field, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.diversion import SinkWriteResult
from elspeth.contracts.enums import CallType
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.plugin_assistance import PluginAssistance
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    MemberSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
)
from elspeth.contracts.url import SanitizedDatabaseUrl
from elspeth.core.canonical import canonical_json
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.clients.azure_search_index import (
    AzureSearchIndexClient,
    AzureSearchIndexClientError,
    IndexValue,
)
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import AzureSearchProviderConfig
from elspeth.plugins.infrastructure.config_base import DataPluginConfig
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.sinks._diversion_attribution import DiversionAttributionRecord, build_diversion_attribution

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LifecycleContext, SinkContext
    from elspeth.contracts.data import PluginSchema

# Azure AI Search document keys: letters, digits, underscore, dash, equal sign.
_AZURE_DOCUMENT_KEY = re.compile(r"^[A-Za-z0-9_\-=]{1,1024}$")
_AZURE_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# Azure AI Search's largest vector field dimension.
_MAX_VECTOR_DIMENSIONS = 4096
# The one per-document status Azure reports about the document itself.
_ROW_ATTRIBUTABLE_DOCUMENT_STATUS = 400
_SCALAR_TYPES: frozenset[type] = frozenset({str, int, float, bool})


class AzureSearchIndexFieldMapping(BaseModel):
    """Names of the ROW columns the sink reads. Values are row field names, not content."""

    model_config = {"frozen": True, "extra": "forbid"}

    id_field: str = Field(description="Row field holding the document key (letters, digits, _, -, =).")
    content_field: str = Field(description="Row field holding the chunk text.")
    title_field: str | None = Field(default=None, description="Row field written to the index's field_title.")
    url_field: str | None = Field(default=None, description="Row field written to the index's field_url.")
    vector_field: str | None = Field(default=None, description="Row field holding a precomputed embedding, written to field_vector.")
    metadata_fields: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Row fields written to index fields of the same name; scalar values only.",
    )


class AzureAISearchIndexSinkConfig(DataPluginConfig):
    """Options for the azure_ai_search_index sink."""

    _plugin_component_type: ClassVar[str | None] = "sink"

    endpoint: str = Field(description="Azure AI Search service URL, https://<service>.search.windows.net.", repr=False)
    index: str = Field(description="Name of the existing index to write into.")
    api_key: str | None = Field(default=None, description="Admin key. Mutually exclusive with use_managed_identity.", repr=False)
    use_managed_identity: bool = Field(default=False, description="Authenticate with the host's managed identity.")
    client_id: str | None = Field(default=None, description="Client id of a user-assigned managed identity.")
    api_version: str = Field(default="2024-07-01", description="Azure AI Search REST API version.")
    request_timeout: float = Field(default=30.0, gt=0, description="Total wall-clock seconds for each index or lookup request.")
    # Index fields are spelled ``field_*`` exactly as the azure_ai_search transform spells them.
    field_id: str = Field(default="id", description="Index key field.")
    field_content: str = Field(default="content", description="Index string field holding the chunk text.")
    field_title: str | None = Field(default=None, description="Optional index field for the citation title.")
    field_url: str | None = Field(default=None, description="Optional index field for the citation link.")
    field_vector: str | None = Field(default=None, description="Optional index vector field, written from field_mapping.vector_field.")
    field_mapping: AzureSearchIndexFieldMapping = Field(description="Maps row fields to the document key, content and other fields.")
    on_duplicate: Literal["overwrite"] = Field(
        default="overwrite",
        description="An existing document with the same key is replaced; overwrite is the only policy.",
    )

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        """The retrieval provider's config model owns every endpoint, auth and field-name rule."""
        AzureSearchProviderConfig(
            endpoint=self.endpoint,
            index=self.index,
            api_key=self.api_key,
            use_managed_identity=self.use_managed_identity,
            client_id=self.client_id,
            api_version=self.api_version,
            request_timeout=self.request_timeout,
            content_field=self.field_content,
            id_field=self.field_id,
            title_field=self.field_title,
            url_field=self.field_url,
            vector_field=self.field_vector if self.field_vector is not None else "contentVector",
        )
        return self

    @model_validator(mode="after")
    def validate_index_fields(self) -> Self:
        fm = self.field_mapping
        for index_option, row_option, index_value, row_value in (
            ("field_title", "title_field", self.field_title, fm.title_field),
            ("field_url", "url_field", self.field_url, fm.url_field),
            ("field_vector", "vector_field", self.field_vector, fm.vector_field),
        ):
            if (index_value is None) != (row_value is None):
                raise ValueError(f"{index_option} and field_mapping.{row_option} must be set together")
        if len(set(fm.metadata_fields)) != len(fm.metadata_fields):
            raise ValueError("field_mapping.metadata_fields must not repeat a field")
        for name in fm.metadata_fields:
            if not _AZURE_FIELD_NAME.match(name):
                raise ValueError(
                    f"field_mapping.metadata_fields entry {name!r} is written to the index field of the same name, "
                    "so it must be an Azure AI Search field name (letters, digits, underscores)"
                )
        written = [self.field_id, self.field_content, self.field_title, self.field_url, self.field_vector, *fm.metadata_fields]
        named = [name for name in written if name is not None]
        if len(set(named)) != len(named):
            raise ValueError("every index field the sink writes must be distinct (field_* options and metadata_fields)")
        return self

    @model_validator(mode="after")
    def validate_field_mapping_against_schema(self) -> Self:
        """Cross-check mapped row fields against a fixed or flexible schema (as chroma_sink did)."""
        if self.schema_config.is_observed or self.schema_config.fields is None:
            return self
        field_types = {f.name: f.field_type for f in self.schema_config.fields}
        fm = self.field_mapping
        checks: list[tuple[str, str | None, frozenset[str]]] = [
            ("id_field", fm.id_field, frozenset({"str", "any"})),
            ("content_field", fm.content_field, frozenset({"str", "any"})),
            ("title_field", fm.title_field, frozenset({"str", "any"})),
            ("url_field", fm.url_field, frozenset({"str", "any"})),
            ("vector_field", fm.vector_field, frozenset({"any"})),
        ]
        checks.extend(("metadata_fields", name, frozenset({"str", "int", "float", "bool", "any"})) for name in fm.metadata_fields)
        for label, name, allowed in checks:
            if name is None:
                continue
            if name not in field_types:
                raise ValueError(
                    f"field_mapping.{label} references '{name}', which is not in the schema. Declared fields: {sorted(field_types)}"
                )
            if field_types[name] not in allowed:
                raise ValueError(
                    f"field_mapping.{label} references '{name}' of type '{field_types[name]}'; allowed types: {sorted(allowed)}"
                )
        return self


class _MemberBinding(TypedDict):
    document_key_hash: str
    member_effect_id: str | None
    ordinal: int
    payload_hash: str


class _PlanEvidence(TypedDict):
    accepted_ordinals: list[int]
    diversion_attribution: list[DiversionAttributionRecord]
    diverted_ordinals: list[int]
    member_count: int
    member_plans_hash: str
    schema: str
    publication_kind: NotRequired[Literal["virtual"]]


class _GroupEvidence(TypedDict):
    classification: str
    effect_id: str
    plan_hash: str
    schema: str


class _MemberEffectMaterial(NamedTuple):
    descriptor: ArtifactDescriptor
    payload_hash: str
    plan_hash: str
    documents_by_ordinal: dict[int, dict[str, IndexValue]]
    diversions: tuple[tuple[int, str], ...]


def _hashable_document(document: Mapping[str, IndexValue]) -> dict[str, IndexValue | list[float]]:
    return {name: list(value) if type(value) is tuple else value for name, value in document.items()}


def _index_values_match(expected: IndexValue, actual: object) -> bool:
    """Compare a written scalar with Azure's read-back; numbers compare by value, bool stays bool."""
    if expected is None or type(expected) is str:
        return actual == expected and type(actual) is type(expected)
    if type(expected) is bool:
        return type(actual) is bool and actual is expected
    if type(expected) is int or type(expected) is float:
        # bool is an int subclass; Azure returns booleans as JSON true/false.
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        return float(actual) == float(expected)
    return False


class AzureAISearchIndexSink(BaseSink, MemberSinkEffectCapability):
    """Write pipeline rows as documents into an Azure AI Search index.

    Trust boundary: rows arrive as Tier 2. Azure's responses are Tier 3 and are
    parsed by ``AzureSearchIndexClient`` into owned types. Each row is one
    member effect: one ``upload`` action, reconciled by reading the document
    back by key.
    """

    name = "azure_ai_search_index"
    determinism = Determinism.EXTERNAL_CALL
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:8c1c4454a5e0c08a"
    config_model = AzureAISearchIndexSinkConfig
    supports_resume = False
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.HTTP
    supported_effect_modes = frozenset({"overwrite"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS})
    effect_mode_remediation = "set on_duplicate=overwrite"
    # A web author never chooses where a server credential is sent; no operator
    # profile kind binds this sink yet, so the web layer refuses it.
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    capability_tags: tuple[str, ...] = ("azure", "search-index", "rag", "vector-store")

    usage_when_to_use: str = (
        "Use to populate an existing Azure AI Search index from rows with a stable document key and chunk text, so the "
        "azure_ai_search transform can retrieve them."
    )
    usage_when_not_to_use: str = (
        "Do not use to create or change an index schema, as an authoritative archive, for resume, or for keys outside "
        "Azure's key alphabet (letters, digits, _, -, =)."
    )
    example_use: str = """sinks:
  policy_index:
    plugin: azure_ai_search_index
    options:
      endpoint: https://catalogue-reference.search.windows.net
      index: approved-documents
      api_key: {secret_ref: AZURE_SEARCH_ADMIN_KEY}
      field_title: title
      field_mapping:
        id_field: doc_id
        content_field: body
        title_field: heading
        metadata_fields:
          - category
      schema:
        mode: fixed
        fields:
          - "doc_id: str"
          - "body: str"
          - "heading: str"
          - "category: str?"
"""

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        del cls
        if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
            return None
        mode: object = "overwrite"
        if "on_duplicate" in config:
            mode = config["on_duplicate"]
        return ResolvedSinkEffectMode(mode) if type(mode) is str else None

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Writes rows as documents into an existing Azure AI Search index that azure_ai_search can query.",
                composer_hints=(
                    "The index must already exist; this sink never creates or alters an index schema. Use the same field_* names as the azure_ai_search transform that will query it.",
                    "field_mapping names ROW fields; field_* options name INDEX fields. field_title/field_url/field_vector are each set together with their field_mapping row field.",
                    "Document keys may contain only letters, digits, _, - and = (at most 1024). A row whose key or content is missing, non-string or invalid, or whose key repeats an earlier row in the batch, is diverted to on_write_failure; valid siblings are written.",
                    "Azure's integrated vectorizer embeds queries only. Documents carry vectors only when rows supply them through field_mapping.vector_field, from the model the index's vectorizer uses; without vectors the index serves keyword and semantic search.",
                    "Writing needs an admin key or a managed identity with write access. Only a per-document 400 diverts a row; every other failure raises so the run retries or stops.",
                    "A replaced document is read back by key to reconcile an interrupted write; vector values are not compared.",
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self._config = AzureAISearchIndexSinkConfig.from_dict(config, plugin_name=self.name)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._config.schema_config,
            "AzureAISearchIndexSinkRowSchema",
            allow_coercion=False,
        )
        self.input_schema = self._schema_class
        fm = self._config.field_mapping
        # The key and content fields are read on every row, so they are
        # requirements that graph build checks against upstream guarantees.
        self.declared_required_fields = self._config.schema_config.get_effective_required_fields() | {fm.id_field, fm.content_field}
        hostname = urllib.parse.urlsplit(self._config.endpoint).hostname
        if hostname is None:
            raise FrameworkBugError("validated Azure AI Search endpoint has no hostname")
        self._hostname = hostname
        self.limiter_service_name = f"azure_ai_search_index:{hostname}"
        self._client: AzureSearchIndexClient | None = None
        self._member_material_cache: tuple[str, SinkEffectPipelineMembersInput, _MemberEffectMaterial] | None = None

    def config_named_input_columns(self) -> frozenset[str]:
        fm = self._config.field_mapping
        optional = {name for name in (fm.title_field, fm.url_field, fm.vector_field) if name is not None}
        return super().config_named_input_columns() | optional | frozenset(fm.metadata_fields)

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        cfg = self._config
        self._client = AzureSearchIndexClient(
            endpoint=cfg.endpoint,
            index=cfg.index,
            api_version=cfg.api_version,
            api_key=cfg.api_key,
            use_managed_identity=cfg.use_managed_identity,
            client_id=cfg.client_id,
            request_timeout=cfg.request_timeout,
            limiter=(ctx.rate_limit_registry.get_limiter(self.limiter_service_name) if ctx.rate_limit_registry is not None else None),
        )

    @property
    def _effect_target(self) -> str:
        index = urllib.parse.quote(self._config.index, safe="")
        api_version = urllib.parse.quote(self._config.api_version, safe="")
        return f"azuresearch://{self._hostname}/{index}?api_version={api_version}"

    def _extract_document(self, member: SinkEffectMember) -> dict[str, IndexValue]:
        """Build the index document for one member, or raise ValueError with a value-free reason."""
        row = deep_thaw(member.row)
        cfg = self._config
        fm = cfg.field_mapping
        try:
            raw_key = row[fm.id_field]
            raw_content = row[fm.content_field]
        except KeyError as exc:
            raise ValueError(f"Azure AI Search index member is missing required field {exc.args[0]!r}") from exc
        if type(raw_key) is not str or type(raw_content) is not str:
            raise ValueError(f"field_mapping fields {fm.id_field!r} and {fm.content_field!r} must hold strings")
        if not _AZURE_DOCUMENT_KEY.match(raw_key):
            raise ValueError(f"field {fm.id_field!r} is not a valid Azure AI Search document key: 1-1024 letters, digits, '_', '-' or '='")
        if not raw_content.strip():
            raise ValueError(f"field {fm.content_field!r} is empty or whitespace-only")
        document: dict[str, IndexValue] = {cfg.field_id: raw_key, cfg.field_content: raw_content}
        for index_name, row_name in ((cfg.field_title, fm.title_field), (cfg.field_url, fm.url_field)):
            if index_name is None or row_name is None:
                continue
            value = row[row_name] if row_name in row else None
            if value is not None and type(value) is not str:
                raise ValueError(f"field {row_name!r} must hold a string or null")
            document[index_name] = value
        if cfg.field_vector is not None and fm.vector_field is not None:
            document[cfg.field_vector] = self._extract_vector(row, fm.vector_field)
        for name in fm.metadata_fields:
            value = row[name] if name in row else None
            if value is not None and type(value) not in _SCALAR_TYPES:
                raise ValueError(f"metadata field {name!r} must hold a str, int, float, bool or null")
            document[name] = value
        return document

    @staticmethod
    def _extract_vector(row: dict[str, Any], field_name: str) -> tuple[float, ...]:
        if field_name not in row:
            raise ValueError(f"vector field {field_name!r} is missing")
        value = row[field_name]
        if type(value) not in (list, tuple) or not value or len(value) > _MAX_VECTOR_DIMENSIONS:
            raise ValueError(f"vector field {field_name!r} must be a non-empty list of at most {_MAX_VECTOR_DIMENSIONS} numbers")
        numbers: list[float] = []
        for item in value:
            # Members hold only finite floats (SinkEffectMember rejects the rest).
            if type(item) not in (int, float):
                raise ValueError(f"vector field {field_name!r} must hold only numbers")
            numbers.append(float(item))
        return tuple(numbers)

    def _member_effect_material(self, effect_id: str, effect_input: SinkEffectPipelineMembersInput) -> _MemberEffectMaterial:
        """Deterministically partition members into publishable documents and diversions."""
        documents_by_ordinal: dict[int, dict[str, IndexValue]] = {}
        diversions: list[tuple[int, str]] = []
        accepted_keys: set[IndexValue] = set()
        key_field = self._config.field_id
        for member in effect_input.members:
            try:
                document = self._extract_document(member)
            except ValueError as exc:
                diversions.append((member.ordinal, str(exc)))
                continue
            # Reconciling an earlier member would otherwise read a later
            # member's document under the same key: the first one publishes.
            if document[key_field] in accepted_keys:
                diversions.append((member.ordinal, "document key repeats an earlier member of this group"))
                continue
            accepted_keys.add(document[key_field])
            documents_by_ordinal[member.ordinal] = document
        ordered = [_hashable_document(documents_by_ordinal[ordinal]) for ordinal in sorted(documents_by_ordinal)]
        payload = canonical_json(ordered).encode("utf-8")
        payload_hash = hashlib.sha256(payload).hexdigest()
        descriptor = ArtifactDescriptor.for_database(
            url=SanitizedDatabaseUrl.from_raw_url(self._effect_target),
            table=self._config.index,
            content_hash=payload_hash,
            payload_size=len(payload),
            row_count=len(documents_by_ordinal),
        )
        bindings: list[_MemberBinding] = []
        for member in effect_input.members:
            if member.ordinal not in documents_by_ordinal:
                continue
            document = documents_by_ordinal[member.ordinal]
            bindings.append(
                {
                    "document_key_hash": stable_hash(document[key_field]),
                    "member_effect_id": member.member_effect_id,
                    "ordinal": member.ordinal,
                    "payload_hash": stable_hash(_hashable_document(document)),
                }
            )
        plan_hash = stable_hash(
            {
                "bindings": bindings,
                "descriptor_hash": stable_hash(
                    {
                        "artifact_type": descriptor.artifact_type,
                        "content_hash": descriptor.content_hash,
                        "metadata": deep_thaw(descriptor.metadata),
                        "path_or_uri": descriptor.path_or_uri,
                        "size_bytes": descriptor.size_bytes,
                    }
                ),
                "diverted": [build_diversion_attribution(ordinal=ordinal, reason=reason).as_mapping() for ordinal, reason in diversions],
                "effect_id": effect_id,
                "index": self._config.index,
                "schema": "azure-ai-search-index-member-effect-plan-v1",
            }
        )
        return _MemberEffectMaterial(descriptor, payload_hash, plan_hash, documents_by_ordinal, tuple(diversions))

    def _material(self, effect_id: str, effect_input: SinkEffectPipelineMembersInput) -> _MemberEffectMaterial:
        # Identity, not equality, keys the cache: the input is deep-frozen, so
        # one object cannot carry different content, and the cache holds a
        # reference so its id cannot be reused (dataverse #89).
        cached = self._member_material_cache
        if cached is not None and cached[0] == effect_id and cached[1] is effect_input:
            return cached[2]
        material = self._member_effect_material(effect_id, effect_input)
        self._member_material_cache = (effect_id, effect_input, material)
        return material

    def inspect_effect(self, request: SinkEffectInspectionRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectInspection:
        del request, ctx
        return SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED, reference="no-inspection-required:v1", evidence={}
        )

    def prepare_effect(self, request: SinkEffectPrepareRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectPlan:
        del ctx
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("Azure AI Search index effects require pipeline member input")
        material = self._material(request.effect_id, request.effect_input)
        member_by_ordinal = {member.ordinal: member for member in request.effect_input.members}
        diversion_attribution: list[DiversionAttributionRecord] = []
        for ordinal, reason in sorted(material.diversions):
            # Live diversion log BEFORE the plan binds: fails closed with
            # FrameworkBugError when no on_write_failure policy is configured.
            self._divert_row(deep_thaw(member_by_ordinal[ordinal].row), row_index=ordinal, reason=reason)
            diversion_attribution.append(build_diversion_attribution(ordinal=ordinal, reason=reason).as_record())
        key_field = self._config.field_id
        safe_evidence: _PlanEvidence = {
            "accepted_ordinals": sorted(material.documents_by_ordinal),
            "diversion_attribution": diversion_attribution,
            "diverted_ordinals": sorted(ordinal for ordinal, _reason in material.diversions),
            "member_count": len(request.effect_input.members),
            "member_plans_hash": stable_hash(
                [
                    {
                        "document_key_hash": stable_hash(document[key_field]),
                        "member_effect_id": member_by_ordinal[ordinal].member_effect_id,
                        "ordinal": ordinal,
                        "payload_hash": stable_hash(_hashable_document(document)),
                    }
                    for ordinal, document in sorted(material.documents_by_ordinal.items())
                ]
            ),
            "schema": "azure-ai-search-index-member-effect-plan-v1",
        }
        # A group with no publishable member performs no external I/O: finalize
        # it as a no-publication effect so diverted members do not wait for an
        # attempt that can never exist.
        descriptor_mode = SinkEffectDescriptorMode.PRECOMPUTED
        if not material.documents_by_ordinal:
            descriptor_mode = SinkEffectDescriptorMode.NO_PUBLICATION
            safe_evidence["publication_kind"] = "virtual"
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            descriptor_mode=descriptor_mode,
            inspection_mode=request.inspection.mode,
            target=self._effect_target,
            plan_hash=material.plan_hash,
            payload_hash=material.payload_hash,
            expected_descriptor=material.descriptor,
            safe_evidence=safe_evidence,
        )

    def _validate_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
    ) -> tuple[dict[str, IndexValue], ArtifactDescriptor]:
        material = self._material(plan.effect_id, effect_input)
        if (
            plan.protocol_version != SINK_EFFECT_PROTOCOL_VERSION
            or plan.input_kind is not SinkEffectInputKind.PIPELINE_MEMBERS
            or plan.descriptor_mode is not SinkEffectDescriptorMode.PRECOMPUTED
            or plan.target != self._effect_target
            or plan.payload_hash != material.payload_hash
            or plan.plan_hash != material.plan_hash
            or plan.expected_descriptor != material.descriptor
        ):
            raise ValueError("Azure AI Search index member effect plan is divergent from the bound input and target")
        if member.ordinal >= len(effect_input.members) or effect_input.members[member.ordinal] != member:
            raise ValueError("Azure AI Search index member does not match its exact stored ordinal")
        if member.member_effect_id is None:
            raise ValueError("Azure AI Search index member effect requires a durable member_effect_id")
        if member.ordinal not in material.documents_by_ordinal:
            raise ValueError("Azure AI Search index member was diverted during preparation and must not reach external I/O")
        return material.documents_by_ordinal[member.ordinal], material.descriptor

    @staticmethod
    def _member_group_evidence(plan: SinkEffectPlan, classification: str) -> _GroupEvidence:
        return {
            "classification": classification,
            "effect_id": plan.effect_id,
            "plan_hash": plan.plan_hash,
            "schema": "azure-ai-search-index-member-effect-result-v1",
        }

    def _require_client(self) -> AzureSearchIndexClient:
        if self._client is None:
            raise FrameworkBugError("Azure AI Search index client is unavailable: on_start() was not called")
        return self._client

    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        del ctx
        client = self._require_client()
        document, descriptor = self._validate_member_effect(plan, member, effect_input)
        # Any raise from here on may follow an applied write; it propagates so
        # the coordinator records response_lost and reconciles.
        outcome = client.index_document(document, key_field=self._config.field_id)
        if not outcome.succeeded:
            if outcome.status_code != _ROW_ATTRIBUTABLE_DOCUMENT_STATUS:
                raise AzureSearchIndexClientError(
                    f"Azure AI Search did not index the document (per-document status {outcome.status_code})",
                    status_code=outcome.status_code,
                )
            # Value-free: Azure's own error message can quote the document.
            reason = f"Azure AI Search rejected the document (per-document status {outcome.status_code})"
            # Live diversion log BEFORE the durable result: fails closed with
            # FrameworkBugError when no on_write_failure policy is configured.
            self._divert_row(deep_thaw(member.row), row_index=member.ordinal, reason=reason)
            attribution = build_diversion_attribution(ordinal=member.ordinal, reason=reason)
            return SinkEffectCommitResult(
                descriptor=descriptor,
                evidence={**self._member_group_evidence(plan, "diverted"), "diversion_attribution": [attribution.as_mapping()]},
                accepted_ordinals=tuple(item.ordinal for item in effect_input.members if item.ordinal != member.ordinal),
                diverted_ordinals=(member.ordinal,),
            )
        return SinkEffectCommitResult(
            descriptor=descriptor,
            evidence=self._member_group_evidence(plan, "committed"),
            accepted_ordinals=tuple(item.ordinal for item in effect_input.members),
            diverted_ordinals=(),
        )

    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        del ctx
        client = self._require_client()
        document, descriptor = self._validate_member_effect(plan, member, effect_input)
        key = document[self._config.field_id]
        if type(key) is not str:
            raise FrameworkBugError("prepared Azure AI Search document key is not a string")
        compared = tuple(name for name in document if name != self._config.field_vector)
        try:
            found = client.lookup_document(key, select=compared)
        except AzureSearchIndexClientError:
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "unverifiable"))
        if found is None:
            return SinkEffectReconcileResult.not_applied(evidence=self._member_group_evidence(plan, "missing"))
        if any(name not in found for name in compared):
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "malformed"))
        if not all(_index_values_match(document[name], found[name]) for name in compared):
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "divergent"))
        return SinkEffectReconcileResult.applied(descriptor, evidence=self._member_group_evidence(plan, "exact"))

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del plan, ctx
        raise FrameworkBugError("Azure AI Search index publication requires durable member-effect coordination")

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del plan, ctx
        raise FrameworkBugError("Azure AI Search index reconciliation requires durable member-effect coordination")

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("AzureAISearchIndexSink publication requires the recoverable sink effect coordinator") from None

    def flush(self) -> None:
        """No-op: each document is written synchronously in its member-effect commit."""

    def close(self) -> None:
        self._member_material_cache = None
        client = self._client
        self._client = None
        if client is not None:
            client.close()
