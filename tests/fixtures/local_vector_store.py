"""An in-memory ``LocalVectorStore`` that ranks by real cosine similarity.

Used by the local vector searcher and index-sink unit tests in place of the
embedded store, so those tests exercise the owned store boundary without the
optional store dependency.
"""

from __future__ import annotations

from elspeth.plugins.infrastructure.clients.embedding import EmbeddingIdentity, HashingEmbedder
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    CollectionState,
    LocalVectorStore,
    LocalVectorStoreError,
    ScalarValue,
    StoredHit,
    StoredPoint,
)


class MemoryVectorStore(LocalVectorStore):
    def __init__(
        self,
        embedder: HashingEmbedder,
        *,
        dimensions: int | None = None,
        exists: bool = True,
        identity: EmbeddingIdentity | None = None,
    ) -> None:
        self.embedder = embedder
        self.dimensions = embedder.dimensions if dimensions is None else dimensions
        self.exists = exists
        # The identity the collection was created for; by default the embedder's own.
        self.identity = embedder.identity if identity is None else identity
        self.points: dict[str, StoredPoint] = {}
        self.error: LocalVectorStoreError | None = None
        self.upserts: list[StoredPoint] = []
        self.created: list[EmbeddingIdentity] = []
        self.closed = False

    def add(self, doc_id: str, text: str, **metadata: ScalarValue) -> None:
        vector = self.embedder.embed(text)
        if vector is None:
            raise AssertionError(f"test document {doc_id!r} has no indexable words")
        self.points[doc_id] = StoredPoint(
            doc_id=doc_id, document=text, embedding=self.embedder.fingerprint, vector=vector, metadata=metadata
        )

    def _check(self) -> None:
        if self.error is not None:
            raise self.error

    def inspect(self, fingerprint: str) -> CollectionState | None:
        self._check()
        if not self.exists:
            return None
        foreign = sum(1 for point in self.points.values() if point.embedding != fingerprint)
        return CollectionState(
            dimensions=self.dimensions,
            cosine=True,
            embedding=self.identity.fingerprint,
            embedding_description=self.identity.description,
            point_count=len(self.points),
            foreign_count=foreign,
        )

    def create(self, identity: EmbeddingIdentity) -> None:
        self._check()
        self.created.append(identity)
        if not self.exists:
            self.exists, self.dimensions, self.identity = True, identity.dimensions, identity

    def query(self, vector: tuple[float, ...], limit: int) -> tuple[list[StoredHit], list[dict[str, object]]]:
        self._check()
        scored = sorted(
            ((sum(a * b for a, b in zip(vector, point.vector, strict=True)), point) for point in self.points.values()),
            key=lambda item: item[0],
            reverse=True,
        )
        hits = [
            StoredHit(doc_id=p.doc_id, document=p.document, embedding=p.embedding, similarity=s, metadata=p.metadata)
            for s, p in scored[:limit]
        ]
        return hits, []

    def upsert(self, point: StoredPoint) -> None:
        self._check()
        self.upserts.append(point)
        self.points[point.doc_id] = point

    def retrieve(self, doc_id: str) -> StoredPoint | None:
        self._check()
        return self.points[doc_id] if doc_id in self.points else None

    def close(self) -> None:
        self.closed = True
