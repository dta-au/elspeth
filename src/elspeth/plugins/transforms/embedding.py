"""Embedding transform: adds a row's vector from an operator-configured embeddings service.

One audited HTTP call per row through ``AuditedHTTPClient`` (the embedder in
``plugins/infrastructure/clients/embedding.py``), so replay and verify answer
from the audit trail as for the LLM transform's calls. The response is Tier 3
and is checked there: shape, the configured dimensions, finite values, not the
zero vector. A transport failure or a 429/5xx is raised for the engine's retry;
anything else fails the row with an error result. There is no fallback vector.

The vectors feed the ``sqlite_vec_index`` sink (``field_mapping.vector_field``
with ``embedding: {provider: openai_compatible, model, dimensions}``), which
records the model and dimensions with the collection so a search with another
model is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism, TransformResult, propagate_contract
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import FrameworkBugError, TransformErrorReason
from elspeth.contracts.plugin_assistance import PluginAssistance
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema import FieldDefinition
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.clients.embedding import (
    EmbeddingError,
    EmbeddingIdentity,
    OpenAICompatibleEmbedder,
    OpenAICompatibleEmbeddingConfig,
    openai_compatible_identity,
)
from elspeth.plugins.infrastructure.config_base import TransformDataConfig

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LifecycleContext, TransformContext


class EmbeddingTransformConfig(TransformDataConfig):
    """Options for the embedding transform. Every option is operator configuration."""

    text_field: str = Field(description="Input row field holding the text to embed.")
    output_field: str = Field(description="Output row field that receives the vector (a list of numbers).")
    embedding: OpenAICompatibleEmbeddingConfig = Field(
        description="The operator-configured embeddings service: endpoint, model, dimensions, key and limits."
    )

    @field_validator("text_field", "output_field")
    @classmethod
    def validate_field_name(cls, value: str) -> str:
        if not value.isidentifier():
            raise ValueError(f"field names must be valid identifiers, got {value!r}")
        return value

    @model_validator(mode="after")
    def validate_distinct_fields(self) -> Self:
        if self.text_field == self.output_field:
            raise ValueError(f"text_field and output_field must differ, both are '{self.text_field}'")
        return self


class _ProbeEmbedder:
    """A no-network stand-in that lets the forward invariant probe drive the real ``process`` path."""

    def __init__(self, identity: EmbeddingIdentity) -> None:
        self.identity = identity

    def embed(self, text: str, *, state_id: str, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> tuple[float, ...] | None:
        del text, state_id, member_token, work_item
        return (1.0,) + (0.0,) * (self.identity.dimensions - 1)


class EmbeddingTransform(BaseTransform):
    """Add the embedding of one text field to each row."""

    name = "embedding"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:2471373bc0eed7b2"
    determinism: Determinism = Determinism.EXTERNAL_CALL
    config_model = EmbeddingTransformConfig
    passes_through_input = True
    # Endpoint, key and limits are operator configuration: the web layer has no
    # profile for this plugin, so the composer cannot offer or configure it.
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    capability_tags: tuple[str, ...] = ("embedding", "vector", "rag")
    # text_field is read; output_field names the column this plugin writes.
    output_naming_config_keys = frozenset({"output_field"})

    usage_when_to_use = (
        "Use to add a meaning-based (semantic) vector for one text field to each row, from an operator-configured "
        "OpenAI-compatible embeddings service, so the sqlite_vec_index sink can store it (field_mapping.vector_field)."
    )
    usage_when_not_to_use = (
        "Not for search or answer generation, and not needed for the offline lexical hashing embedding, which the "
        "sqlite_vec_index sink computes itself."
    )
    example_use = (
        "transform:\n"
        "  plugin: embedding\n"
        "  options:\n"
        "    text_field: body\n"
        "    output_field: body_vector\n"
        "    embedding:\n"
        "      provider: openai_compatible\n"
        "      endpoint: https://embeddings.example.com/v1\n"
        "      model: text-embedding-3-small\n"
        "      dimensions: 1536\n"
        "      api_key: {secret_ref: EMBEDDING_API_KEY}\n"
        "    schema: {mode: observed}"
    )

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal no-I/O config for the ADR-009 forward invariant."""
        return {
            "text_field": "embedding_probe_text",
            "output_field": "embedding_probe_vector",
            "embedding": {
                "provider": "openai_compatible",
                "endpoint": "https://embeddings.example.com/v1",
                "model": "invariant-probe",
                "dimensions": 8,
            },
            "schema": {"mode": "observed"},
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = EmbeddingTransformConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._text_field = cfg.text_field
        self._output_field = cfg.output_field
        self._embedding = cfg.embedding
        self._identity = openai_compatible_identity(cfg.embedding)
        self.declared_string_input_fields = frozenset({cfg.text_field})
        self.declared_output_fields = frozenset({cfg.output_field})
        self._reject_input_options_naming_created_fields({"text_field": cfg.text_field})
        self.input_schema, self.output_schema = self._create_schemas(cfg.schema_config, self.name, adds_fields=True)
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)
        self._embedder: OpenAICompatibleEmbedder | _ProbeEmbedder | None = None

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The vector field: a list of numbers, typed ``any`` (the schema language has no list type)."""
        return (FieldDefinition(self._output_field, "any", required=True),)

    def forward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        return [self._augment_invariant_probe_row(probe, field_name="embedding_probe_text", value="probe text")]

    def execute_forward_invariant_probe(self, probe_rows: list[PipelineRow], ctx: Any) -> TransformResult:
        """Drive the real process path with a no-network embedder."""
        original_embedder = self._embedder
        original_on_start_called = self._on_start_called
        try:
            self._embedder = _ProbeEmbedder(self._identity)
            self._on_start_called = True
            return super().execute_forward_invariant_probe(probe_rows, ctx)
        finally:
            self._on_start_called = original_on_start_called
            self._embedder = original_embedder

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        if ctx.landscape is None:
            raise FrameworkBugError("EmbeddingTransform requires landscape — orchestrator must inject it before on_start().")
        self._embedder = OpenAICompatibleEmbedder(
            self._embedding,
            execution=ctx.landscape,
            run_id=ctx.run_id,
            telemetry_emit=ctx.telemetry_emit,
            limiter=ctx.rate_limit_registry.get_limiter(self.name) if ctx.rate_limit_registry is not None else None,
            call_mode_session=ctx.call_mode_session,
        )

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        if not self._on_start_called or self._embedder is None:
            raise RuntimeError(f"{self.__class__.__name__}.process() called before on_start().")
        if ctx.state_id is None:
            raise RuntimeError(f"{self.__class__.__name__} requires state_id on TransformContext.")
        # Row values are row data: a missing or non-string text fails the row, never the run.
        output = row.to_dict()
        if self._text_field not in output:
            return TransformResult.error({"reason": "missing_field", "field": self._text_field}, retryable=False)
        text = output[self._text_field]
        if type(text) is not str:
            return TransformResult.error(
                {"reason": "type_mismatch", "field": self._text_field, "expected": "str", "actual": type(text).__name__},
                retryable=False,
            )
        if len(text) > self._embedding.max_input_chars:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._text_field, "cause": "longer_than_max_input_chars"}, retryable=False
            )
        try:
            vector = self._embedder.embed(
                text, state_id=ctx.state_id, member_token=ctx.require_member_token(), work_item=ctx.require_work_item()
            )
        except EmbeddingError as exc:
            if exc.retryable:
                raise  # The engine retries transport failures, then fails the row.
            reason: TransformErrorReason = {
                "reason": "api_call_failed" if exc.status_code is not None else "malformed_response",
                "error": str(exc),
                "field": self._text_field,
            }
            if exc.status_code is not None:
                reason["status_code"] = exc.status_code
            return TransformResult.error(reason, retryable=False)
        if vector is None:
            return TransformResult.error({"reason": "invalid_input", "field": self._text_field, "cause": "empty_text"}, retryable=False)
        output[self._output_field] = list(vector)
        output_contract = propagate_contract(input_contract=row.contract, output_row=output, transform_adds_fields=True)
        output_contract = self._align_output_contract(self._apply_declared_output_field_contracts(output_contract))
        return TransformResult.success(
            PipelineRow(output, output_contract),
            success_reason={
                "action": "enriched",
                "fields_added": [self._output_field],
                "metadata": {"embedding": self._identity.fingerprint, "dimensions": self._identity.dimensions},
            },
        )

    def close(self) -> None:
        """Each call opens and closes its own client; nothing is held between rows."""
        self._embedder = None

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Adds a semantic vector for one text field to each row, from an operator-configured embeddings service.",
                composer_hints=(
                    "The embeddings service (endpoint, model, dimensions, key) is operator configuration; the key is an environment secret reference.",
                    "Feed output_field to sqlite_vec_index as field_mapping.vector_field, with embedding: {provider: openai_compatible} naming the same model and dimensions; search with sqlite_vec_search using the same model.",
                    "A missing, non-string, blank or over-long text, or a malformed response, fails that row; transport failures and 429/5xx are retried first.",
                ),
            )
        return None
