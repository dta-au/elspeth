"""Local vector store RAG retrieval transform.

The provider-neutral work lives in ``rag.core.RetrievalTransformBase``. This
plugin owns the local collection options (typed and top-level, so the
composer's planner sees them) and the readiness path: the collection check
runs through the platform's ``runtime_preflight`` facility as an audited,
retried operation and refuses a missing, empty or mismatched collection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from pydantic import Field, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import FrameworkBugError, RuntimePreflightFailedError
from elspeth.contracts.plugin_assistance import PluginAssistance
from elspeth.contracts.plugin_capabilities import ContentTrust, WebConfigAuthority
from elspeth.plugins.infrastructure.clients.embedding import EmbeddingConfig
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    LocalVectorConnection,
    LocalVectorSearchProvider,
    LocalVectorStoreError,
    build_query_embedder,
)
from elspeth.plugins.infrastructure.clients.retrieval.local_vector_store import check_local_vector_runtime, open_local_vector_store
from elspeth.plugins.transforms.rag.core import RetrievalOutputConfig, RetrievalTransformBase

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LifecycleContext


class LocalVectorSearchConfig(RetrievalOutputConfig):
    """Options for the local vector search transform."""

    collection: str = Field(description="Collection to search, as written by the matching index sink.")
    persist_directory: str = Field(description="Local folder holding the store, as written by the matching index sink.")
    embedding: EmbeddingConfig = Field(
        description=(
            "Query embedding: hashing (lexical, offline) or openai_compatible (an operator-configured embeddings service, one "
            "audited call per query). Its model and dimensions must match the ones the collection was built with."
        )
    )

    def connection(self) -> LocalVectorConnection:
        return LocalVectorConnection(collection=self.collection, persist_directory=self.persist_directory)

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        self.connection()
        return self


class LocalVectorSearchTransform(RetrievalTransformBase):
    """RAG retrieval from a local vector collection built by the matching index sink."""

    name = "sqlite_vec_search"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:992968c062110e23"
    determinism: Determinism = Determinism.EXTERNAL_CALL
    config_model = LocalVectorSearchConfig
    passes_through_input = True
    content_trust = ContentTrust.UNTRUSTED
    # A transform's top-level persist_directory is not a confined web path key,
    # so the web layer must not offer this plugin until it is: no resolver.
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    requires_runtime_preflight = True
    capability_tags: tuple[str, ...] = ("rag", "retrieval", "vector-search", "local")
    _provider_label = "sqlite_vec_search"

    usage_when_to_use = (
        "Use for RAG retrieval from a local vector collection built by the sqlite_vec_index sink: it returns ranked, "
        "provenance-bearing context for a downstream llm transform. Matching is lexical with embedding provider hashing "
        "and by meaning with an openai_compatible embedding model. Retrieved text is untrusted before LLM consumption "
        "even when it comes from an approved collection."
    )
    usage_when_not_to_use = (
        "Not for indexing or answer generation: build the collection with sqlite_vec_index, and add an llm transform "
        "after retrieval when an answer is required. Use azure_ai_search for Azure AI Search."
    )
    example_use = (
        "transform:\n"
        "  plugin: sqlite_vec_search\n"
        "  options:\n"
        "    output_prefix: policy\n"
        "    query_field: question\n"
        "    collection: approved_documents\n"
        "    persist_directory: outputs/vector-store\n"
        "    embedding: {provider: hashing, dimensions: 512}\n"
        "    top_k: 5\n"
        "    schema: {mode: observed}"
    )

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal no-I/O config for the ADR-009 forward invariant."""
        return {
            "output_prefix": "policy",
            "query_field": "rag_probe_query",
            "collection": "invariant-probe",
            "persist_directory": "invariant-probe-store",
            "embedding": {"provider": "hashing"},
            "schema": {"mode": "observed"},
        }

    def __init__(self, config: dict[str, Any]) -> None:
        self._search_config = LocalVectorSearchConfig.from_dict(config, plugin_name=self.name)
        super().__init__(config, self._search_config)

    def _build_searcher(self, ctx: LifecycleContext) -> LocalVectorSearchProvider:
        if ctx.landscape is None:
            raise FrameworkBugError("LocalVectorSearchTransform requires landscape — orchestrator must inject it before on_start().")
        connection = self._search_config.connection()
        # Replay answers from the audit trail and never opens the store, so only
        # live and verify runs need the extension; refuse those clearly at start.
        if ctx.call_mode_session is None or ctx.call_mode_session.mode is not RunMode.REPLAY:
            try:
                check_local_vector_runtime()
            except LocalVectorStoreError as exc:
                raise RuntimeError(f"{self.name} cannot start: {exc}") from exc
        return LocalVectorSearchProvider(
            collection=connection.collection,
            embedder=build_query_embedder(
                self._search_config.embedding,
                execution=ctx.landscape,
                run_id=ctx.run_id,
                telemetry_emit=ctx.telemetry_emit,
                limiter=ctx.rate_limit_registry.get_limiter(self.name) if ctx.rate_limit_registry is not None else None,
                call_mode_session=ctx.call_mode_session,
            ),
            # Opened on first live use: a replay host needs no store file.
            open_store=lambda: open_local_vector_store(connection, create=False),
            provider_label=self._provider_label,
            execution=ctx.landscape,
            call_mode_session=ctx.call_mode_session,
        )

    def runtime_preflight(self, ctx: LifecycleContext) -> None:
        """Refuse to load rows against a missing, empty, unreadable or mismatched collection."""
        searcher = self._searcher
        if searcher is None:
            raise FrameworkBugError("LocalVectorSearchTransform runtime_preflight called before provider initialization")
        if not isinstance(searcher, LocalVectorSearchProvider):
            raise FrameworkBugError(f"LocalVectorSearchTransform requires a LocalVectorSearchProvider; received {type(searcher).__name__}.")
        if ctx.operation_id is None:
            raise FrameworkBugError("LocalVectorSearchTransform runtime_preflight requires an operation audit parent")
        try:
            readiness = searcher.runtime_preflight(operation_id=ctx.operation_id, coordination_token=ctx.require_coordination_token())
        except RetrievalError as exc:
            raise RuntimePreflightFailedError(plugin_name=self.name, provider=self._provider_label, cause=exc) from exc
        if readiness.count is None or readiness.count <= 0:
            raise RuntimePreflightFailedError(
                plugin_name=self.name,
                provider=self._provider_label,
                cause=RetrievalError(readiness.message, retryable=False),
            )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary=(
                    "RAG retrieval from a local vector collection. Builds a query from row fields and returns ranked, "
                    "cited chunks for downstream LLM grounding."
                ),
                composer_hints=(
                    "Pair it with an llm transform that reads {output_prefix}__rag_context.",
                    "collection and persist_directory must match the sqlite_vec_index sink that built the collection, and the embedding model and dimensions must match the ones it records; a mismatched or empty collection refuses the run before the first row.",
                    "embedding.provider: hashing is lexical: a query scores by the words it shares with a document, so phrase queries in the documents' own words. A query with no indexable words fails that row.",
                    "embedding.provider: openai_compatible makes one audited call per query to an operator-configured service; a failed or malformed embedding fails that row (transport failures are retried first).",
                    "A query template sees its query_field and the row fields declared in required_input_fields; declare each other static row read by its carried name. [] intentionally exposes the whole row but cannot prove field-scoped shield coverage.",
                    "top_k and min_score interact — high min_score plus low top_k may return zero chunks. Configure on_no_results to handle the empty-result case.",
                ),
            )
        return None
