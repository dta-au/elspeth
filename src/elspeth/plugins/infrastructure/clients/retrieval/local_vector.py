"""Local, embedded vector store: the owned store boundary and the searcher.

``LocalVectorStore`` is the only code that touches a store's client. It parses
everything the store returns at the Tier-3 boundary into the owned types below
(``CollectionState``, ``StoredHit``, ``StoredPoint``) and raises
``LocalVectorStoreError`` for any failure, so the searcher and the index sink
never see the store's own objects.

``LocalVectorSearchProvider`` owns what does not depend on the store: query
embedding, one VECTOR call record per search and per readiness check, and the
live / replay / verify arms (ported from the removed Chroma provider). Replay
never opens the store: it is opened on first live use, so a replay host needs
no copy of the data folder.

A collection records the identity of the embedding that builds it (provider,
model, size: ``EmbeddingIdentity``), and every stored point records its
fingerprint. A collection built by a different embedding, or holding any point
that was, is refused before the first row, by the search transform's readiness
check and by the index sink's start check, and such a hit is skipped if one
appears later. A query embedded with one model never searches vectors from
another.
"""

from __future__ import annotations

import math
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.probes import CollectionReadinessResult
from elspeth.plugins.infrastructure.clients.embedding import (
    EmbeddingError,
    EmbeddingIdentity,
    HashingEmbedder,
    HashingEmbeddingConfig,
    OpenAICompatibleEmbedder,
    OpenAICompatibleEmbeddingConfig,
)
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.infrastructure.clients.retrieval.types import RetrievalChunk

if TYPE_CHECKING:
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_mode import CallModeSession
    from elspeth.contracts.contexts import LimiterProtocol
    from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
    from elspeth.contracts.scheduler import TokenWorkItem
    from elspeth.plugins.infrastructure.clients.base import TelemetryEmitCallback

ScalarValue = str | int | float | bool | None
# The embedders a collection can be searched with: owned types, dispatched nominally.
QueryEmbedder = HashingEmbedder | OpenAICompatibleEmbedder

_COLLECTION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,62}[A-Za-z0-9]$")


class LocalVectorConnection(BaseModel):
    """Where a local collection lives. Shared by the index sink and the search transform."""

    model_config = {"frozen": True, "extra": "forbid"}

    collection: str = Field(description="Collection name: 3-64 letters, digits, '_' or '-', starting and ending alphanumeric.")
    persist_directory: str = Field(description="Local folder holding the store. The index sink creates it; the search transform reads it.")

    @field_validator("collection")
    @classmethod
    def validate_collection(cls, value: str) -> str:
        if not _COLLECTION_NAME.match(value):
            raise ValueError("collection must be 3-64 letters, digits, '_' or '-', starting and ending with a letter or digit")
        return value

    @field_validator("persist_directory")
    @classmethod
    def validate_persist_directory(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("persist_directory must not be empty")
        if ".." in PurePath(value).parts:
            raise ValueError("persist_directory must not contain '..' path components")
        return value


class SkippedHit(TypedDict):
    """A value-free reason one stored hit was left out of a search result."""

    reason: str
    id: str | None


class _ReadinessRequest(TypedDict):
    collection: str
    dimensions: int
    embedding: str
    operation: str


class _CallErrorData(TypedDict):
    error_type: str
    message: str
    retryable: bool


class _AbsentCollectionPayload(TypedDict):
    collection_exists: Literal[False]


class _CollectionStatePayload(TypedDict):
    collection_exists: Literal[True]
    cosine: bool
    dimensions: int
    embedding: str
    embedding_description: str
    foreign_count: int
    point_count: int


class LocalVectorStoreError(Exception):
    """A store operation that failed; ``retryable`` says whether a retry can help."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class CollectionState:
    """What the store reports about an existing collection."""

    dimensions: int
    cosine: bool
    # The identity the collection was created for (fingerprint and description).
    embedding: str
    embedding_description: str
    point_count: int
    # Points whose recorded embedder fingerprint is not the one asked about.
    foreign_count: int


@dataclass(frozen=True, slots=True)
class StoredHit:
    """One search hit, parsed by the store adapter."""

    doc_id: str
    document: str
    embedding: str
    similarity: float
    metadata: Mapping[str, ScalarValue]

    def __post_init__(self) -> None:
        freeze_fields(self, "metadata")


@dataclass(frozen=True, slots=True)
class StoredPoint:
    """One document as written to, and read back from, a collection."""

    doc_id: str
    document: str
    embedding: str
    vector: tuple[float, ...]
    metadata: Mapping[str, ScalarValue]

    def __post_init__(self) -> None:
        freeze_fields(self, "metadata")


class LocalVectorStore(ABC):
    """One collection of one local store. Every method raises LocalVectorStoreError on failure."""

    @abstractmethod
    def inspect(self, fingerprint: str) -> CollectionState | None:
        """The collection's shape and counts, or None when it does not exist."""

    @abstractmethod
    def create(self, identity: EmbeddingIdentity) -> None:
        """Create the collection for cosine similarity over vectors of ``identity``; a no-op when it already exists."""

    @abstractmethod
    def query(self, vector: tuple[float, ...], limit: int) -> tuple[list[StoredHit], list[SkippedHit]]:
        """Up to ``limit`` nearest points by cosine similarity, plus a value-free reason for each unusable hit."""

    @abstractmethod
    def upsert(self, point: StoredPoint) -> None:
        """Write ``point``, replacing any point with the same ``doc_id``."""

    @abstractmethod
    def retrieve(self, doc_id: str) -> StoredPoint | None:
        """The point stored for ``doc_id`` (vector included), or None when there is none."""

    @abstractmethod
    def close(self) -> None:
        """Release the store's client and any lock it holds."""


def build_query_embedder(
    config: HashingEmbeddingConfig | OpenAICompatibleEmbeddingConfig,
    *,
    execution: CallRecorder,
    run_id: str,
    telemetry_emit: TelemetryEmitCallback,
    limiter: LimiterProtocol | None,
    call_mode_session: CallModeSession | None,
) -> QueryEmbedder:
    """The embedder for ``config``; an HTTP embedder records every call through ``execution``."""
    if isinstance(config, HashingEmbeddingConfig):
        return HashingEmbedder(config)
    return OpenAICompatibleEmbedder(
        config,
        execution=execution,
        run_id=run_id,
        telemetry_emit=telemetry_emit,
        limiter=limiter,
        call_mode_session=call_mode_session,
    )


def collection_refusal(state: CollectionState, identity: EmbeddingIdentity) -> str | None:
    """Why ``state`` cannot be used with vectors of ``identity``, or None when it can. Never quotes stored documents."""
    if not state.cosine:
        return "the collection does not use cosine distance"
    if state.dimensions != identity.dimensions:
        return f"the collection holds {state.dimensions}-dimension vectors; the embedding produces {identity.dimensions}"
    if state.embedding != identity.fingerprint:
        return f"the collection was built with {state.embedding_description}; this configuration uses {identity.description}"
    if state.foreign_count > 0:
        return f"{state.foreign_count} stored point(s) were built by a different embedding source or size"
    return None


def vectors_match(stored: tuple[float, ...], expected: tuple[float, ...]) -> bool:
    """Equal within float32 storage rounding (stores may keep vectors as float32)."""
    return len(stored) == len(expected) and all(
        math.isclose(left, right, rel_tol=1e-6, abs_tol=1e-6) for left, right in zip(stored, expected, strict=True)
    )


class LocalVectorSearchProvider:
    """RetrievalSearcher over a local vector store, with full call recording."""

    def __init__(
        self,
        *,
        collection: str,
        embedder: QueryEmbedder,
        open_store: Callable[[], LocalVectorStore],
        provider_label: str,
        execution: CallRecorder,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        self._collection = collection
        self._embedder = embedder
        self._open_store = open_store
        self._label = provider_label
        self._execution = execution
        self._call_mode_session = call_mode_session
        self._store: LocalVectorStore | None = None
        self.last_skipped_count: int = 0
        self.last_skipped_reasons: list[dict[str, Any]] = []

    def _mode(self) -> RunMode | None:
        return None if self._call_mode_session is None else self._call_mode_session.mode

    def _session(self) -> CallModeSession:
        if self._call_mode_session is None:
            raise FrameworkBugError(f"{self._label} reached a replay or verify arm without a call-mode session")
        return self._call_mode_session

    def _live_store(self) -> LocalVectorStore:
        if self._store is None:
            self._store = self._open_store()
        return self._store

    # ------------------------------------------------------------------ search

    def search(
        self,
        query: str,
        top_k: int,
        min_score: float,
        *,
        state_id: str,
        token_id: str | None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RetrievalChunk]:
        del token_id
        self.last_skipped_count = 0
        self.last_skipped_reasons = []
        # The hashing embedder is local and deterministic, so every run mode
        # refuses the same wordless query before any call is allocated. The HTTP
        # embedder's call is recorded (and replayed) before the search call.
        if isinstance(self._embedder, HashingEmbedder):
            vector = self._embedder.embed(query)
        else:
            try:
                vector = self._embedder.embed(query, state_id=state_id, member_token=member_token, work_item=work_item)
            except EmbeddingError as exc:
                raise RetrievalError(f"{self._label} query embedding failed: {exc}", retryable=exc.retryable) from exc
        if vector is None:
            raise RetrievalError(f"{self._label} query has no indexable words to embed", retryable=False)
        request = RawCallPayload(
            {
                "collection": self._collection,
                "embedding": self._embedder.fingerprint,
                "min_score": min_score,
                "query": query,
                "top_k": top_k,
            }
        )
        call_index = self._execution.allocate_call_index(state_id, member_token=member_token, work_item=work_item)
        if self._mode() is RunMode.REPLAY:
            return self._replay_search(request, call_index, state_id=state_id, member_token=member_token, work_item=work_item)
        if self._mode() is RunMode.VERIFY:
            self._session().admit_verify_call(
                call_type=CallType.VECTOR,
                request_data=request.to_dict(),
                current_state_id=state_id,
                current_operation_id=None,
                current_call_index=call_index,
            )
        started = time.monotonic()
        try:
            hits, skipped = self._live_store().query(vector, top_k)
            chunks, foreign = self._chunks(hits, min_score)
        except LocalVectorStoreError as exc:
            self._record_search(state_id, call_index, request, started, member_token, work_item, error=exc)
            raise RetrievalError(f"{self._label} search failed: {exc}", retryable=exc.retryable) from exc
        except RetrievalError as exc:
            self._record_search(state_id, call_index, request, started, member_token, work_item, error=exc)
            raise
        skipped = [*skipped, *foreign]
        response = RawCallPayload(
            {
                "chunks": [
                    {"content": chunk.content, "metadata": deep_thaw(chunk.metadata), "score": chunk.score, "source_id": chunk.source_id}
                    for chunk in chunks
                ],
                "result_count": len(chunks),
                "skipped_count": len(skipped),
                "skipped_items": skipped,
                "top_score": chunks[0].score if chunks else None,
            }
        )
        self._record_search(state_id, call_index, request, started, member_token, work_item, response=response)
        self.last_skipped_count = len(skipped)
        self.last_skipped_reasons = [dict(item) for item in skipped]
        return chunks

    def _chunks(self, hits: list[StoredHit], min_score: float) -> tuple[list[RetrievalChunk], list[SkippedHit]]:
        chunks: list[RetrievalChunk] = []
        foreign: list[SkippedHit] = []
        for hit in hits:
            if hit.embedding != self._embedder.fingerprint:
                foreign.append({"reason": "foreign_embedding", "id": hit.doc_id})
                continue
            # Cosine similarity lies in [-1, 1]; the retrieval score is that
            # similarity with unrelated and opposed texts at 0.
            score = max(0.0, min(1.0, hit.similarity))
            if score < min_score:
                continue
            try:
                chunk = RetrievalChunk(content=hit.document, score=score, source_id=hit.doc_id, metadata=dict(deep_thaw(hit.metadata)))
            except ValueError as exc:
                raise RetrievalError(f"{self._label} produced an invalid chunk: {exc}", retryable=False) from exc
            chunks.append(chunk)
        chunks.sort(key=lambda chunk: chunk.score, reverse=True)
        return chunks, foreign

    def _record_search(
        self,
        state_id: str,
        call_index: int,
        request: RawCallPayload,
        started: float,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        *,
        response: RawCallPayload | None = None,
        error: LocalVectorStoreError | RetrievalError | None = None,
    ) -> None:
        error_data = None if error is None else {"error_type": type(error).__name__, "message": str(error), "retryable": error.retryable}
        status = CallStatus.SUCCESS if error is None else CallStatus.ERROR
        recorded = self._execution.record_call(
            state_id=state_id,
            call_index=call_index,
            call_type=CallType.VECTOR,
            status=status,
            request_data=request,
            response_data=response,
            error=None if error_data is None else RawCallPayload(error_data),
            latency_ms=round((time.monotonic() - started) * 1000),
            member_token=member_token,
            work_item=work_item,
        )
        if self._mode() is RunMode.VERIFY:
            self._session().verify_call(
                call_type=CallType.VECTOR,
                request_data=request.to_dict(),
                current_state_id=state_id,
                current_operation_id=None,
                current_call_index=call_index,
                current_call_id=recorded.call_id,
                live_status=status,
                live_response_data=None if response is None else response.to_dict(),
                live_error_data=error_data,
            )

    def _replay_search(
        self,
        request: RawCallPayload,
        call_index: int,
        *,
        state_id: str,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RetrievalChunk]:
        evidence = self._session().replay_call(
            call_type=CallType.VECTOR,
            request_data=request.to_dict(),
            current_state_id=state_id,
            current_operation_id=None,
            current_call_index=call_index,
        )
        response = evidence.response_data
        if evidence.status is not CallStatus.SUCCESS or response is None:
            raise RetrievalError(f"{self._label} replay source call did not succeed or has no retained response", retryable=False)
        chunks, skips = self._replayed_chunks(response)
        self._execution.record_call(
            state_id=state_id,
            call_index=call_index,
            call_type=CallType.VECTOR,
            status=CallStatus.SUCCESS,
            request_data=request,
            response_data=RawCallPayload(deep_thaw(response)),
            latency_ms=evidence.latency_ms,
            source_call_id=evidence.source_call_id,
            member_token=member_token,
            work_item=work_item,
        )
        self.last_skipped_count = len(skips)
        self.last_skipped_reasons = [dict(item) for item in skips]
        return chunks

    def _replayed_chunks(self, response: Mapping[str, Any]) -> tuple[list[RetrievalChunk], list[SkippedHit]]:
        """Rebuild chunks from our own retained call record (Tier 1): any gap or inconsistency is corruption."""
        record = deep_thaw(response)
        raw_chunks, skips = record["chunks"], record["skipped_items"]
        result_count, skipped_count, top_score = record["result_count"], record["skipped_count"], record["top_score"]
        if type(raw_chunks) is not list or type(skips) is not list or any(type(item) is not dict for item in [*raw_chunks, *skips]):
            raise AuditIntegrityError(f"{self._label} replay source call has malformed retained evidence")
        chunks: list[RetrievalChunk] = []
        for raw in raw_chunks:
            content, score, source_id, metadata = raw["content"], raw["score"], raw["source_id"], raw["metadata"]
            if type(content) is not str or type(score) not in (int, float) or type(source_id) is not str or type(metadata) is not dict:
                raise AuditIntegrityError(f"{self._label} replay source call has a malformed retained chunk")
            chunks.append(RetrievalChunk(content=content, score=float(score), source_id=source_id, metadata=metadata))
        if (
            type(result_count) is not int
            or result_count != len(chunks)
            or type(skipped_count) is not int
            or skipped_count != len(skips)
            or (top_score is None) != (not chunks)
            or (top_score is not None and (type(top_score) not in (int, float) or float(top_score) != chunks[0].score))
            or any(left.score < right.score for left, right in pairwise(chunks))
        ):
            raise AuditIntegrityError(f"{self._label} replay source call has inconsistent retained evidence")
        skipped: list[SkippedHit] = []
        for raw_skip in skips:
            if set(raw_skip) != {"id", "reason"}:
                raise AuditIntegrityError(f"{self._label} replay source call has a malformed retained skip")
            reason, skipped_id = raw_skip["reason"], raw_skip["id"]
            if type(reason) is not str or (skipped_id is not None and type(skipped_id) is not str):
                raise AuditIntegrityError(f"{self._label} replay source call has a malformed retained skip")
            skipped.append({"reason": reason, "id": skipped_id})
        return chunks, skipped

    # --------------------------------------------------------------- readiness

    def runtime_preflight(self, *, operation_id: str, coordination_token: CoordinationToken) -> CollectionReadinessResult:
        """Inspect the collection beneath the engine's preflight operation, recorded as a VECTOR call.

        Returns the readiness count (None when the collection does not exist).
        Raises RetrievalError when the store cannot be read, or when the
        collection cannot be used with this embedder.
        """
        request: _ReadinessRequest = {
            "collection": self._collection,
            "dimensions": self._embedder.dimensions,
            "embedding": self._embedder.fingerprint,
            "operation": "readiness_inspect",
        }
        call_index = self._execution.allocate_operation_call_index(operation_id, coordination_token=coordination_token)
        if self._mode() is RunMode.REPLAY:
            evidence = self._session().replay_call(
                call_type=CallType.VECTOR,
                request_data=request,
                current_state_id=None,
                current_operation_id=operation_id,
                current_call_index=call_index,
            )
            retained = evidence.response_data
            if evidence.status is not CallStatus.SUCCESS or retained is None:
                raise RetrievalError(f"{self._label} replay readiness has no successful retained response", retryable=False)
            state = self._replayed_state(retained)
            self._execution.record_operation_call(
                operation_id=operation_id,
                call_type=CallType.VECTOR,
                status=CallStatus.SUCCESS,
                request_data=RawCallPayload(request),
                response_data=RawCallPayload(_state_payload(state)),
                latency_ms=evidence.latency_ms,
                call_index=call_index,
                source_call_id=evidence.source_call_id,
                coordination_token=coordination_token,
            )
            return self._readiness(state)
        if self._mode() is RunMode.VERIFY:
            self._session().admit_verify_call(
                call_type=CallType.VECTOR,
                request_data=request,
                current_state_id=None,
                current_operation_id=operation_id,
                current_call_index=call_index,
            )
        started = time.monotonic()
        try:
            state = self._live_store().inspect(self._embedder.fingerprint)
        except LocalVectorStoreError as exc:
            error_data: _CallErrorData = {"error_type": type(exc).__name__, "message": str(exc), "retryable": exc.retryable}
            self._record_readiness(operation_id, coordination_token, call_index, request, started, error_data=error_data)
            raise RetrievalError(f"{self._label} collection '{self._collection}' is unreadable: {exc}", retryable=False) from exc
        self._record_readiness(operation_id, coordination_token, call_index, request, started, response_data=_state_payload(state))
        return self._readiness(state)

    def _record_readiness(
        self,
        operation_id: str,
        coordination_token: CoordinationToken,
        call_index: int,
        request: _ReadinessRequest,
        started: float,
        *,
        response_data: _AbsentCollectionPayload | _CollectionStatePayload | None = None,
        error_data: _CallErrorData | None = None,
    ) -> None:
        status = CallStatus.SUCCESS if error_data is None else CallStatus.ERROR
        recorded = self._execution.record_operation_call(
            operation_id=operation_id,
            call_type=CallType.VECTOR,
            status=status,
            request_data=RawCallPayload(request),
            response_data=None if response_data is None else RawCallPayload(response_data),
            error=None if error_data is None else RawCallPayload(error_data),
            latency_ms=round((time.monotonic() - started) * 1000),
            call_index=call_index,
            coordination_token=coordination_token,
        )
        if self._mode() is RunMode.VERIFY:
            self._session().verify_call(
                call_type=CallType.VECTOR,
                request_data=request,
                current_state_id=None,
                current_operation_id=operation_id,
                current_call_index=call_index,
                current_call_id=recorded.call_id,
                live_status=status,
                live_response_data=response_data,
                live_error_data=error_data,
            )

    def _replayed_state(self, retained: Mapping[str, Any]) -> CollectionState | None:
        """Rebuild the collection state from our own retained call record (Tier 1)."""
        exists = retained["collection_exists"]
        if exists is False and len(retained) == 1:
            return None
        values = (retained["dimensions"], retained["point_count"], retained["foreign_count"])
        cosine = retained["cosine"]
        embedding, description = retained["embedding"], retained["embedding_description"]
        if (
            exists is not True
            or type(cosine) is not bool
            or type(embedding) is not str
            or type(description) is not str
            or any(type(value) is not int or value < 0 for value in values)
        ):
            raise AuditIntegrityError(f"{self._label} replay readiness has malformed retained evidence")
        dimensions, point_count, foreign_count = values
        return CollectionState(
            dimensions=dimensions,
            cosine=cosine,
            embedding=embedding,
            embedding_description=description,
            point_count=point_count,
            foreign_count=foreign_count,
        )

    def _readiness(self, state: CollectionState | None) -> CollectionReadinessResult:
        if state is None:
            return CollectionReadinessResult(
                collection=self._collection, reachable=True, count=None, message=f"Collection '{self._collection}' does not exist"
            )
        refusal = collection_refusal(state, self._embedder.identity)
        if refusal is not None:
            raise RetrievalError(f"{self._label} collection '{self._collection}' cannot be searched: {refusal}", retryable=False)
        count = state.point_count
        message = f"Collection '{self._collection}' has {count} documents" if count > 0 else f"Collection '{self._collection}' is empty"
        return CollectionReadinessResult(collection=self._collection, reachable=True, count=count, message=message)

    def close(self) -> None:
        store = self._store
        self._store = None
        if store is not None:
            store.close()


def _state_payload(state: CollectionState | None) -> _AbsentCollectionPayload | _CollectionStatePayload:
    if state is None:
        return {"collection_exists": False}
    return {
        "collection_exists": True,
        "cosine": state.cosine,
        "dimensions": state.dimensions,
        "embedding": state.embedding,
        "embedding_description": state.embedding_description,
        "foreign_count": state.foreign_count,
        "point_count": state.point_count,
    }
