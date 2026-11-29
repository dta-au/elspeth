"""Local vector index sink plugin.

Writes pipeline rows as embedded documents into a collection of a local,
embedded vector store, which the matching search transform reads. The sink
never calls an embedding service. Its vector comes from one of two places:

- ``embedding: {provider: hashing}``: the sink embeds the text itself, locally
  and deterministically, while the effect is prepared;
- ``embedding: {provider: openai_compatible, model, dimensions}`` with
  ``field_mapping.vector_field``: the row carries a vector produced upstream by
  the ``embedding`` transform (whose calls are audited there), and the sink
  checks its length against the declared dimensions.

Either way the vector is bound into the effect plan, and the collection
records the declared embedding identity, so a search with another model is
refused.
"""

from __future__ import annotations

import hashlib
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
from elspeth.plugins.infrastructure.clients.embedding import (
    HashingEmbedder,
    HashingEmbeddingConfig,
    IndexEmbeddingConfig,
    OpenAICompatibleVectorsConfig,
    index_embedding_identity,
)
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    LocalVectorConnection,
    LocalVectorStore,
    LocalVectorStoreError,
    ScalarValue,
    StoredPoint,
    collection_refusal,
    vectors_match,
)
from elspeth.plugins.infrastructure.clients.retrieval.local_vector_store import LOCAL_VECTOR_STORE_KIND, open_local_vector_store
from elspeth.plugins.infrastructure.config_base import DataPluginConfig
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.sinks._diversion_attribution import DiversionAttributionRecord, build_diversion_attribution

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LifecycleContext, SinkContext
    from elspeth.contracts.data import PluginSchema

_MAX_DOC_ID_LENGTH = 512
_SCALAR_TYPES: frozenset[type] = frozenset({str, int, float, bool})
_PLAN_SCHEMA = "local-vector-index-member-effect-plan-v2"
_RESULT_SCHEMA = "local-vector-index-member-effect-result-v1"


class LocalVectorIndexFieldMapping(BaseModel):
    """Names of the ROW fields the sink reads. Values are row field names, not content."""

    model_config = {"frozen": True, "extra": "forbid"}

    id_field: str = Field(description="Row field holding the document id (a non-empty string).")
    content_field: str = Field(description="Row field holding the document text to store (and to embed, under hashing).")
    vector_field: str | None = Field(
        default=None,
        description="Row field holding the document's vector, from the embedding transform; required with provider openai_compatible.",
    )
    metadata_fields: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Row fields stored as citation metadata; scalar values only. An absent field is not stored.",
    )


class LocalVectorIndexSinkConfig(DataPluginConfig):
    """Options for the local vector index sink."""

    _plugin_component_type: ClassVar[str | None] = "sink"

    collection: str = Field(description="Collection to write; created on first use.")
    persist_directory: str = Field(description="Local folder holding the store; created if absent.")
    embedding: IndexEmbeddingConfig = Field(
        description=(
            "hashing: the sink embeds the text itself (lexical). openai_compatible: names the model and dimensions of the "
            "vectors rows carry in field_mapping.vector_field. The search transform must use the same model and dimensions."
        )
    )
    field_mapping: LocalVectorIndexFieldMapping = Field(description="Maps row fields to the document id, text and metadata.")
    on_duplicate: Literal["overwrite"] = Field(
        default="overwrite",
        description="A stored document with the same id is replaced; overwrite is the only policy.",
    )

    def connection(self) -> LocalVectorConnection:
        return LocalVectorConnection(collection=self.collection, persist_directory=self.persist_directory)

    @model_validator(mode="after")
    def validate_vector_source(self) -> Self:
        vector_field = self.field_mapping.vector_field
        if isinstance(self.embedding, HashingEmbeddingConfig) and vector_field is not None:
            raise ValueError(
                "field_mapping.vector_field is for row vectors; with embedding provider hashing the sink embeds the text itself"
            )
        if isinstance(self.embedding, OpenAICompatibleVectorsConfig) and vector_field is None:
            raise ValueError(
                "embedding provider openai_compatible needs field_mapping.vector_field: the row field the embedding transform wrote"
            )
        return self

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        self.connection()
        return self

    @model_validator(mode="after")
    def validate_field_mapping(self) -> Self:
        fm = self.field_mapping
        named = [fm.id_field, fm.content_field, *([fm.vector_field] if fm.vector_field is not None else []), *fm.metadata_fields]
        if len(set(named)) != len(named):
            raise ValueError("field_mapping must name distinct row fields")
        if self.schema_config.is_observed or self.schema_config.fields is None:
            return self
        field_types = {f.name: f.field_type for f in self.schema_config.fields}
        checks: list[tuple[str, str, frozenset[str]]] = [
            ("id_field", fm.id_field, frozenset({"str", "any"})),
            ("content_field", fm.content_field, frozenset({"str", "any"})),
        ]
        if fm.vector_field is not None:
            checks.append(("vector_field", fm.vector_field, frozenset({"any"})))
        checks.extend(("metadata_fields", name, frozenset({"str", "int", "float", "bool", "any"})) for name in fm.metadata_fields)
        for label, name, allowed in checks:
            if name not in field_types:
                raise ValueError(
                    f"field_mapping.{label} references '{name}', which is not in the schema. Declared fields: {sorted(field_types)}"
                )
            if field_types[name] not in allowed:
                raise ValueError(
                    f"field_mapping.{label} references '{name}' of type '{field_types[name]}'; allowed types: {sorted(allowed)}"
                )
        return self


class _PointBinding(TypedDict):
    doc_id: str
    document: str
    embedding: str
    metadata: dict[str, ScalarValue]
    vector: list[float]


class _MemberBinding(TypedDict):
    doc_id_hash: str
    member_effect_id: str | None
    ordinal: int
    payload_hash: str


class _PlanEvidence(TypedDict):
    accepted_ordinals: list[int]
    diversion_attribution: list[DiversionAttributionRecord]
    diverted_ordinals: list[int]
    embedding: str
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
    points_by_ordinal: dict[int, StoredPoint]
    diversions: tuple[tuple[int, str], ...]


def _point_binding(point: StoredPoint) -> _PointBinding:
    # A row vector is not a function of the document, so the vector itself is bound.
    return {
        "doc_id": point.doc_id,
        "document": point.document,
        "embedding": point.embedding,
        "metadata": deep_thaw(point.metadata),
        "vector": list(point.vector),
    }


def _scalars_match(expected: Mapping[str, ScalarValue], actual: Mapping[str, ScalarValue]) -> bool:
    """Exact metadata equality, with bool kept distinct from int."""
    if set(expected) != set(actual):
        return False
    return all(type(expected[name]) is type(actual[name]) and expected[name] == actual[name] for name in expected)


class LocalVectorIndexSink(BaseSink, MemberSinkEffectCapability):
    """Write pipeline rows as embedded documents into a local vector collection.

    Trust boundary: rows arrive as Tier 2. Everything the store returns is
    parsed by the ``LocalVectorStore`` adapter into owned types. Each row is
    one member effect: one upsert, reconciled by reading the point back by id.
    """

    name = "sqlite_vec_index"
    determinism = Determinism.IO_WRITE
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:d25b28d129030f9a"
    config_model = LocalVectorIndexSinkConfig
    supports_resume = False
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.VECTOR
    supported_effect_modes = frozenset({"overwrite"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS})
    effect_mode_remediation = "set on_duplicate=overwrite"
    # persist_directory is a confined sink path key, but no web profile or
    # session folder binding is reviewed for this sink yet: the web layer refuses it.
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    capability_tags: tuple[str, ...] = ("vector-store", "embedding", "rag", "local")

    usage_when_to_use: str = (
        "Use to build a local vector collection from rows with a stable string id and text, for the matching search "
        "transform to retrieve. With embedding provider hashing the sink embeds the text itself (lexical: shared words, "
        "offline); with openai_compatible it stores the vectors an upstream embedding transform wrote to the row."
    )
    usage_when_not_to_use: str = (
        "Do not use as an authoritative archive, for resume, for collections of more than a few tens of thousands of "
        "documents, or for nested metadata. The sink never calls an embedding service itself."
    )
    example_use: str = """sinks:
  policy_index:
    plugin: sqlite_vec_index
    options:
      collection: approved_documents
      persist_directory: outputs/vector-store
      embedding:
        provider: hashing
        dimensions: 512
      field_mapping:
        id_field: doc_id
        content_field: body
        metadata_fields:
          - title
      schema:
        mode: fixed
        fields:
          - "doc_id: str"
          - "body: str"
          - "title: str?"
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
                summary="Writes rows as embedded documents into a local vector collection that the matching search transform queries.",
                composer_hints=(
                    "Index and search must use the same collection, persist_directory and embedding model and dimensions; the collection records its embedding, and a search with another is refused before the first row.",
                    "embedding.provider: hashing is lexical: the sink embeds the text itself and matches shared words, not meaning. Larger dimensions reduce hash collisions.",
                    "embedding.provider: openai_compatible declares only model and dimensions, and needs field_mapping.vector_field: the row field an upstream embedding transform wrote with the same model.",
                    "A row whose id or text is missing, non-string or empty, whose text has no indexable words (hashing), whose vector is missing, not a list of numbers, the wrong length or all zeros, whose metadata value is not a scalar, or whose id repeats an earlier row in the batch, is diverted to on_write_failure; valid siblings are written.",
                    "Index in one pipeline and search in another that declares depends_on on it, so every document is written before the first query.",
                    "on_duplicate accepts only overwrite (the default). The sink does not support resume; plan reruns around stable ids.",
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self._config = LocalVectorIndexSinkConfig.from_dict(config, plugin_name=self.name)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._config.schema_config,
            "LocalVectorIndexSinkRowSchema",
            allow_coercion=False,
        )
        self.input_schema = self._schema_class
        fm = self._config.field_mapping
        # The id and text fields are read on every row, so graph build checks
        # them against upstream guarantees; absent metadata fields are skipped.
        read_fields = {fm.id_field, fm.content_field} | ({fm.vector_field} if fm.vector_field is not None else set())
        self.declared_required_fields = self._config.schema_config.get_effective_required_fields() | read_fields
        self._identity = index_embedding_identity(self._config.embedding)
        # Only hashing embeds in the sink; otherwise rows carry their vectors.
        self._embedder = HashingEmbedder(self._config.embedding) if isinstance(self._config.embedding, HashingEmbeddingConfig) else None
        self._store: LocalVectorStore | None = None
        self._member_material_cache: tuple[str, SinkEffectPipelineMembersInput, _MemberEffectMaterial] | None = None

    def config_named_input_columns(self) -> frozenset[str]:
        return super().config_named_input_columns() | frozenset(self._config.field_mapping.metadata_fields)

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        try:
            store = open_local_vector_store(self._config.connection(), create=True)
        except LocalVectorStoreError as exc:
            raise RuntimeError(f"{self.name} cannot open the store for collection {self._config.collection!r}: {exc}") from exc
        # close() is not called after a failed on_start, so a refused store is
        # released here.
        try:
            state = store.inspect(self._identity.fingerprint)
            if state is None:
                # Several workers may start at once: create is a no-op when another
                # process created the collection first, so re-inspect what now exists.
                store.create(self._identity)
                state = store.inspect(self._identity.fingerprint)
                if state is None:
                    raise LocalVectorStoreError("the collection was not created", retryable=False)
            refusal = collection_refusal(state, self._identity)
            if refusal is not None:
                raise ValueError(
                    f"{self.name} refuses collection {self._config.collection!r}: {refusal}. Use the embedding it was "
                    "built with, or a different collection name."
                )
        except LocalVectorStoreError as exc:
            store.close()
            raise RuntimeError(f"{self.name} cannot open collection {self._config.collection!r}: {exc}") from exc
        except ValueError:
            store.close()
            raise
        self._store = store

    @property
    def _effect_target(self) -> str:
        binding = stable_hash({"persist_directory": self._config.persist_directory, "store": LOCAL_VECTOR_STORE_KIND})
        collection = urllib.parse.quote(self._config.collection, safe="")
        return f"localvector://{LOCAL_VECTOR_STORE_KIND}/{collection}?binding={binding}"

    def _extract_point(self, member: SinkEffectMember) -> StoredPoint:
        """Build the point for one member, or raise ValueError with a value-free reason."""
        row = deep_thaw(member.row)
        fm = self._config.field_mapping
        try:
            raw_id = row[fm.id_field]
            raw_content = row[fm.content_field]
        except KeyError as exc:
            raise ValueError(f"local vector index member is missing required field {exc.args[0]!r}") from exc
        if type(raw_id) is not str or type(raw_content) is not str:
            raise ValueError(f"field_mapping fields {fm.id_field!r} and {fm.content_field!r} must hold strings")
        if not raw_id.strip() or len(raw_id) > _MAX_DOC_ID_LENGTH:
            raise ValueError(f"field {fm.id_field!r} must be a non-blank id of at most {_MAX_DOC_ID_LENGTH} characters")
        if not raw_content.strip():
            raise ValueError(f"field {fm.content_field!r} is empty or whitespace-only")
        if self._embedder is not None:
            vector = self._embedder.embed(raw_content)
            if vector is None:
                raise ValueError(f"field {fm.content_field!r} has no indexable words to embed")
        else:
            if fm.vector_field is None:
                raise FrameworkBugError("row vectors are configured without field_mapping.vector_field")
            vector = self._row_vector(row, fm.vector_field)
        metadata: dict[str, ScalarValue] = {}
        for name in fm.metadata_fields:
            if name not in row:
                continue
            value = row[name]
            if value is not None and type(value) not in _SCALAR_TYPES:
                raise ValueError(f"metadata field {name!r} must hold a str, int, float, bool or null")
            metadata[name] = value
        return StoredPoint(doc_id=raw_id, document=raw_content, embedding=self._identity.fingerprint, vector=vector, metadata=metadata)

    def _row_vector(self, row: Mapping[str, Any], field_name: str) -> tuple[float, ...]:
        """The row's vector, checked against the declared dimensions, or ValueError with a value-free reason."""
        if field_name not in row:
            raise ValueError(f"vector field {field_name!r} is missing")
        value = row[field_name]
        dimensions = self._identity.dimensions
        if type(value) not in (list, tuple) or len(value) != dimensions:
            raise ValueError(f"vector field {field_name!r} must be a list of {dimensions} numbers ({self._identity.description})")
        numbers: list[float] = []
        for item in value:
            # Members hold only finite floats and safe-range ints (SinkEffectMember rejects the rest).
            if type(item) not in (int, float):
                raise ValueError(f"vector field {field_name!r} must hold only numbers")
            numbers.append(float(item))
        if not any(numbers):
            raise ValueError(f"vector field {field_name!r} is the zero vector, which has no direction to search by")
        return tuple(numbers)

    def _member_effect_material(self, effect_id: str, effect_input: SinkEffectPipelineMembersInput) -> _MemberEffectMaterial:
        """Deterministically partition members into publishable points and diversions."""
        points_by_ordinal: dict[int, StoredPoint] = {}
        diversions: list[tuple[int, str]] = []
        accepted_ids: set[str] = set()
        for member in effect_input.members:
            try:
                point = self._extract_point(member)
            except ValueError as exc:
                diversions.append((member.ordinal, str(exc)))
                continue
            # Reconciling an earlier member would otherwise read a later
            # member's point under the same id: the first one publishes.
            if point.doc_id in accepted_ids:
                diversions.append((member.ordinal, "document id repeats an earlier member of this group"))
                continue
            accepted_ids.add(point.doc_id)
            points_by_ordinal[member.ordinal] = point
        payload = canonical_json([_point_binding(points_by_ordinal[ordinal]) for ordinal in sorted(points_by_ordinal)]).encode("utf-8")
        payload_hash = hashlib.sha256(payload).hexdigest()
        descriptor = ArtifactDescriptor.for_database(
            url=SanitizedDatabaseUrl.from_raw_url(self._effect_target),
            table=self._config.collection,
            content_hash=payload_hash,
            payload_size=len(payload),
            row_count=len(points_by_ordinal),
        )
        plan_hash = stable_hash(
            {
                "bindings": self._member_bindings(effect_input, points_by_ordinal),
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
                "collection": self._config.collection,
                "schema": _PLAN_SCHEMA,
            }
        )
        return _MemberEffectMaterial(descriptor, payload_hash, plan_hash, points_by_ordinal, tuple(diversions))

    @staticmethod
    def _member_bindings(
        effect_input: SinkEffectPipelineMembersInput, points_by_ordinal: Mapping[int, StoredPoint]
    ) -> list[_MemberBinding]:
        bindings: list[_MemberBinding] = []
        for member in effect_input.members:
            if member.ordinal not in points_by_ordinal:
                continue
            point = points_by_ordinal[member.ordinal]
            bindings.append(
                {
                    "doc_id_hash": stable_hash(point.doc_id),
                    "member_effect_id": member.member_effect_id,
                    "ordinal": member.ordinal,
                    "payload_hash": stable_hash(_point_binding(point)),
                }
            )
        return bindings

    def _material(self, effect_id: str, effect_input: SinkEffectPipelineMembersInput) -> _MemberEffectMaterial:
        # Identity, not equality, keys the cache: the input is deep-frozen, so
        # one object cannot carry different content, and the cache holds a
        # reference so its id cannot be reused.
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
            raise TypeError("local vector index effects require pipeline member input")
        material = self._material(request.effect_id, request.effect_input)
        member_by_ordinal = {member.ordinal: member for member in request.effect_input.members}
        diversion_attribution: list[DiversionAttributionRecord] = []
        for ordinal, reason in sorted(material.diversions):
            # Live diversion log BEFORE the plan binds: fails closed with
            # FrameworkBugError when no on_write_failure policy is configured.
            self._divert_row(deep_thaw(member_by_ordinal[ordinal].row), row_index=ordinal, reason=reason)
            diversion_attribution.append(build_diversion_attribution(ordinal=ordinal, reason=reason).as_record())
        safe_evidence: _PlanEvidence = {
            "accepted_ordinals": sorted(material.points_by_ordinal),
            "diversion_attribution": diversion_attribution,
            "diverted_ordinals": sorted(ordinal for ordinal, _reason in material.diversions),
            "embedding": self._identity.fingerprint,
            "member_count": len(request.effect_input.members),
            "member_plans_hash": stable_hash(self._member_bindings(request.effect_input, material.points_by_ordinal)),
            "schema": _PLAN_SCHEMA,
        }
        # A group with no publishable member performs no store I/O: finalize it
        # as a no-publication effect so diverted members do not wait for an
        # attempt that can never exist.
        descriptor_mode = SinkEffectDescriptorMode.PRECOMPUTED
        if not material.points_by_ordinal:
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
    ) -> tuple[StoredPoint, ArtifactDescriptor]:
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
            raise ValueError("local vector index member effect plan is divergent from the bound input and target")
        if member.ordinal >= len(effect_input.members) or effect_input.members[member.ordinal] != member:
            raise ValueError("local vector index member does not match its exact stored ordinal")
        if member.member_effect_id is None:
            raise ValueError("local vector index member effect requires a durable member_effect_id")
        if member.ordinal not in material.points_by_ordinal:
            raise ValueError("local vector index member was diverted during preparation and must not reach the store")
        return material.points_by_ordinal[member.ordinal], material.descriptor

    @staticmethod
    def _member_group_evidence(plan: SinkEffectPlan, classification: str) -> _GroupEvidence:
        return {"classification": classification, "effect_id": plan.effect_id, "plan_hash": plan.plan_hash, "schema": _RESULT_SCHEMA}

    def _require_store(self) -> LocalVectorStore:
        if self._store is None:
            raise FrameworkBugError("local vector store is unavailable: on_start() was not called")
        return self._store

    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        del ctx
        store = self._require_store()
        point, descriptor = self._validate_member_effect(plan, member, effect_input)
        # A store failure is never row-attributable (the point was validated in
        # prepare). It propagates so the coordinator records response_lost and
        # reconciles by reading the point back.
        store.upsert(point)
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
        store = self._require_store()
        point, descriptor = self._validate_member_effect(plan, member, effect_input)
        try:
            found = store.retrieve(point.doc_id)
        except LocalVectorStoreError:
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "unverifiable"))
        if found is None:
            return SinkEffectReconcileResult.not_applied(evidence=self._member_group_evidence(plan, "missing"))
        if (
            found.doc_id != point.doc_id
            or found.document != point.document
            or found.embedding != point.embedding
            or not _scalars_match(point.metadata, found.metadata)
            or not vectors_match(found.vector, point.vector)
        ):
            return SinkEffectReconcileResult.unknown(evidence=self._member_group_evidence(plan, "divergent"))
        return SinkEffectReconcileResult.applied(descriptor, evidence=self._member_group_evidence(plan, "exact"))

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del plan, ctx
        raise FrameworkBugError("local vector index publication requires durable member-effect coordination")

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del plan, ctx
        raise FrameworkBugError("local vector index reconciliation requires durable member-effect coordination")

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("LocalVectorIndexSink publication requires the recoverable sink effect coordinator") from None

    def flush(self) -> None:
        """No-op: each point is written synchronously in its member-effect commit."""

    def close(self) -> None:
        self._member_material_cache = None
        store = self._store
        self._store = None
        if store is not None:
            store.close()
