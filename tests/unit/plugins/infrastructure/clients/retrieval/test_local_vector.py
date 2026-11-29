"""LocalVectorSearchProvider against an in-memory store: live, replay, verify and readiness arms.

The store is an owned ``LocalVectorStore`` double that ranks by real cosine
similarity, so ranking, clamping and skipping run on real vectors. Replay
evidence is built from what the live arm recorded and passed through the real
``ReplayCallEvidence`` freeze, never from hand-made frozen literals.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

import pytest

from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.plugins.infrastructure.clients.embedding import (
    HashingEmbedder,
    HashingEmbeddingConfig,
    OpenAICompatibleVectorsConfig,
    openai_compatible_identity,
)
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    CollectionState,
    LocalVectorConnection,
    LocalVectorSearchProvider,
    LocalVectorStore,
    LocalVectorStoreError,
    StoredHit,
    StoredPoint,
    collection_refusal,
    vectors_match,
)
from tests.fixtures.local_vector_store import MemoryVectorStore
from tests.fixtures.mock_audit import mock_audit_authority, mock_item_audit_authority

_EMBEDDER = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=256))
_DOCUMENTS = {
    "refunds": "Refunds are paid within ten working days of approval.",
    "passwords": "Passwords must be rotated every quarter.",
    "travel": "Travel claims need receipts and manager approval.",
}


@dataclass
class _FakeCall:
    call_id: str


@dataclass
class _Recorder:
    call_indices: dict[str, int] = field(default_factory=dict)
    operation_call_indices: dict[str, int] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str, *, member_token: object, work_item: object) -> int:
        index = self.call_indices.get(state_id, 0)
        self.call_indices[state_id] = index + 1
        return index

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: object) -> int:
        index = self.operation_call_indices.get(operation_id, 0)
        self.operation_call_indices[operation_id] = index + 1
        return index

    def record_call(self, **kwargs: Any) -> _FakeCall:
        self.calls.append(kwargs)
        return _FakeCall(call_id=f"call-{len(self.calls)}")

    def record_operation_call(self, **kwargs: Any) -> _FakeCall:
        return self.record_call(**kwargs)


class _OrderedStore(MemoryVectorStore):
    def __init__(self, order: list[str]) -> None:
        super().__init__(_EMBEDDER)
        self.order = order

    def query(self, vector: tuple[float, ...], limit: int) -> tuple[list[StoredHit], list[dict[str, object]]]:
        self.order.append("query")
        return super().query(vector, limit)


def _store_with_foreign_point() -> MemoryVectorStore:
    store = _store()
    store.points["foreign"] = StoredPoint("foreign", "refunds", "other-fingerprint", store.points["refunds"].vector, {})
    return store


def _store() -> MemoryVectorStore:
    store = MemoryVectorStore(_EMBEDDER)
    for doc_id, text in _DOCUMENTS.items():
        store.add(doc_id, text, title=doc_id.title())
    return store


def _provider(
    store: LocalVectorStore | None = None, *, session: CallModeSession | None = None, recorder: _Recorder | None = None
) -> tuple[LocalVectorSearchProvider, _Recorder]:
    recorder = recorder if recorder is not None else _Recorder()

    def open_store() -> LocalVectorStore:
        if store is None:
            raise AssertionError("the store was opened")
        return store

    provider = LocalVectorSearchProvider(
        collection="approved_documents",
        embedder=_EMBEDDER,
        open_store=open_store,
        provider_label="local_vector_test",
        execution=recorder,
        call_mode_session=session,
    )
    return provider, recorder


def _search(provider: LocalVectorSearchProvider, query: str, top_k: int = 3, min_score: float = 0.0) -> list[Any]:
    return provider.search(query, top_k, min_score, state_id="state-1", token_id=None, **mock_item_audit_authority())


def _preflight(provider: LocalVectorSearchProvider) -> Any:
    authority = mock_audit_authority()
    return provider.runtime_preflight(operation_id="operation-1", coordination_token=authority["coordination_token"])


def _session(mode: RunMode) -> MagicMock:
    session = MagicMock(spec=CallModeSession)
    session.mode = mode
    return session


def _evidence(recorded: dict[str, Any]) -> ReplayCallEvidence:
    return ReplayCallEvidence(
        source_call_id="source-call-1",
        status=recorded["status"],
        response_data=recorded["response_data"].to_dict(),
        error_data=None,
        latency_ms=3,
    )


class TestConnection:
    @pytest.mark.parametrize(
        ("options", "message"),
        [
            pytest.param({"collection": "ab"}, "3-64", id="short-collection"),
            pytest.param({"collection": "-bad-"}, "3-64", id="collection-edges"),
            pytest.param({"persist_directory": "data/../escape"}, "'..'", id="traversal"),
            pytest.param({"persist_directory": "  "}, "empty", id="blank-path"),
        ],
    )
    def test_invalid_connection_is_refused(self, options: dict[str, object], message: str) -> None:
        base: dict[str, object] = {
            "collection": "approved_documents",
            "persist_directory": "outputs/store",
        }
        with pytest.raises(ValueError, match=message):
            LocalVectorConnection.model_validate({**base, **options})


class TestHelpers:
    def test_collection_refusal_names_each_mismatch(self) -> None:
        identity = _EMBEDDER.identity

        def state(
            dimensions: int = 256, *, cosine: bool = True, embedding: str = identity.fingerprint, foreign: int = 0
        ) -> CollectionState:
            return CollectionState(dimensions, cosine, embedding, "the built-with description", 3, foreign)

        assert collection_refusal(state(), identity) is None
        assert "cosine" in str(collection_refusal(state(cosine=False), identity))
        assert "128-dimension" in str(collection_refusal(state(128), identity))
        assert "2 stored point(s)" in str(collection_refusal(state(foreign=2), identity))
        # Same size, another model: the recorded identity names both sides.
        other_model = collection_refusal(state(embedding="another-fingerprint"), identity)
        assert other_model == f"the collection was built with the built-with description; this configuration uses {identity.description}"

    def test_an_http_model_never_matches_a_hashing_collection_of_the_same_size(self) -> None:
        declared = OpenAICompatibleVectorsConfig(provider="openai_compatible", model="m", dimensions=256)
        hashing_state = CollectionState(256, True, _EMBEDDER.fingerprint, _EMBEDDER.identity.description, 3, 0)
        assert "built with hashing, 256 dimensions" in str(collection_refusal(hashing_state, openai_compatible_identity(declared)))

    def test_vectors_match_tolerates_float32_rounding_only(self) -> None:
        vector = _EMBEDDER.embed("refunds")
        assert vector is not None
        rounded = tuple(float(f"{value:.7g}") for value in vector)
        assert vectors_match(rounded, vector)
        assert not vectors_match(vector[:-1], vector)
        assert not vectors_match(tuple(value + 1e-3 for value in vector), vector)


class TestLiveSearch:
    def test_ranks_by_shared_words_and_records_one_vector_call(self) -> None:
        provider, recorder = _provider(_store())
        chunks = _search(provider, "how long until refunds are paid")
        assert chunks[0].source_id == "refunds"
        assert chunks[0].metadata == {"title": "Refunds"}
        assert [chunk.score for chunk in chunks] == sorted((chunk.score for chunk in chunks), reverse=True)
        assert all(0.0 <= chunk.score <= 1.0 for chunk in chunks)
        (call,) = recorder.calls
        assert call["call_type"] is CallType.VECTOR
        assert call["status"] is CallStatus.SUCCESS
        request = call["request_data"].to_dict()
        assert request == {
            "collection": "approved_documents",
            "embedding": _EMBEDDER.fingerprint,
            "min_score": 0.0,
            "query": "how long until refunds are paid",
            "top_k": 3,
        }
        response = call["response_data"].to_dict()
        assert response["result_count"] == len(chunks)
        assert response["top_score"] == chunks[0].score

    def test_min_score_drops_weak_hits_and_negative_similarity_clamps_to_zero(self) -> None:
        provider, _recorder = _provider(_store())
        strong = _search(provider, "refunds paid working days", min_score=0.3)
        assert [chunk.source_id for chunk in strong] == ["refunds"]
        everything = _search(provider, "refunds paid working days", min_score=0.0)
        assert {chunk.source_id for chunk in everything} == set(_DOCUMENTS)
        assert min(chunk.score for chunk in everything) >= 0.0

    def test_a_hit_from_another_embedding_is_skipped_with_a_reason(self) -> None:
        store = _store()
        other = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=512))
        store.points["foreign"] = StoredPoint(
            doc_id="foreign",
            document="refunds refunds refunds",
            embedding=other.fingerprint,
            vector=store.points["refunds"].vector,
            metadata={},
        )
        provider, recorder = _provider(store)
        chunks = _search(provider, "refunds", top_k=4)
        assert "foreign" not in {chunk.source_id for chunk in chunks}
        assert provider.last_skipped_count == 1
        assert provider.last_skipped_reasons == [{"reason": "foreign_embedding", "id": "foreign"}]
        assert recorder.calls[0]["response_data"].to_dict()["skipped_count"] == 1

    def test_a_query_without_indexable_words_fails_the_row_before_any_call(self) -> None:
        provider, recorder = _provider(_store())
        with pytest.raises(RetrievalError, match="no indexable words") as raised:
            _search(provider, "the and of")
        assert raised.value.retryable is False
        assert recorder.calls == []
        assert recorder.call_indices == {}

    @pytest.mark.parametrize("retryable", [True, False])
    def test_a_store_failure_records_an_error_call_and_keeps_its_retryability(self, retryable: bool) -> None:
        store = _store()
        store.error = LocalVectorStoreError("store unavailable", retryable=retryable)
        provider, recorder = _provider(store)
        with pytest.raises(RetrievalError) as raised:
            _search(provider, "refunds")
        assert raised.value.retryable is retryable
        (call,) = recorder.calls
        assert call["status"] is CallStatus.ERROR
        assert call["error"].to_dict() == {"error_type": "LocalVectorStoreError", "message": "store unavailable", "retryable": retryable}

    def test_skip_state_resets_on_every_search(self) -> None:
        store = _store()
        store.points["foreign"] = StoredPoint("foreign", "refunds", "other-fingerprint", store.points["refunds"].vector, {})
        provider, _recorder = _provider(store)
        _search(provider, "refunds", top_k=4)
        assert provider.last_skipped_count == 1
        store.error = LocalVectorStoreError("down", retryable=True)
        with pytest.raises(RetrievalError):
            _search(provider, "refunds")
        assert provider.last_skipped_count == 0
        assert provider.last_skipped_reasons == []

    def test_close_releases_an_opened_store_only(self) -> None:
        unopened, _recorder = _provider(None)
        unopened.close()
        store = _store()
        provider, _recorder = _provider(store)
        _search(provider, "refunds")
        provider.close()
        assert store.closed


class TestReplay:
    def test_replay_restores_the_recorded_chunks_without_opening_the_store(self) -> None:
        live, live_recorder = _provider(_store())
        live_chunks = _search(live, "refunds approval")
        session = _session(RunMode.REPLAY)
        session.replay_call.return_value = _evidence(live_recorder.calls[0])
        replay, recorder = _provider(None, session=session)
        chunks = _search(replay, "refunds approval")
        assert chunks == live_chunks
        session.replay_call.assert_called_once()
        assert session.replay_call.call_args.kwargs["call_type"] is CallType.VECTOR
        assert session.replay_call.call_args.kwargs["request_data"] == live_recorder.calls[0]["request_data"].to_dict()
        assert recorder.calls[0]["source_call_id"] == "source-call-1"
        assert recorder.calls[0]["response_data"].to_dict() == live_recorder.calls[0]["response_data"].to_dict()

    def test_replay_of_a_failed_source_call_fails_the_row(self) -> None:
        session = _session(RunMode.REPLAY)
        session.replay_call.return_value = ReplayCallEvidence(
            source_call_id="source-call-1", status=CallStatus.ERROR, response_data=None, error_data={"message": "x"}, latency_ms=1
        )
        replay, _recorder = _provider(None, session=session)
        with pytest.raises(RetrievalError, match="did not succeed"):
            _search(replay, "refunds")

    @pytest.mark.parametrize(
        "corrupt",
        [
            pytest.param(lambda r: r.update(result_count=r["result_count"] + 1), id="count-mismatch"),
            pytest.param(lambda r: r.update(top_score=0.01), id="top-score-mismatch"),
            pytest.param(lambda r: r["chunks"].reverse(), id="unordered"),
            pytest.param(lambda r: r["chunks"][0].update(score="0.5"), id="score-type"),
        ],
    )
    def test_inconsistent_retained_evidence_is_an_integrity_failure(self, corrupt: Any) -> None:
        live, live_recorder = _provider(_store())
        _search(live, "refunds approval")
        response = live_recorder.calls[0]["response_data"].to_dict()
        assert response["result_count"] >= 2
        corrupt(response)
        session = _session(RunMode.REPLAY)
        session.replay_call.return_value = ReplayCallEvidence(
            source_call_id="source-call-1", status=CallStatus.SUCCESS, response_data=response, error_data=None, latency_ms=1
        )
        replay, _recorder = _provider(None, session=session)
        with pytest.raises(AuditIntegrityError):
            _search(replay, "refunds approval")


class TestVerify:
    def test_verify_admits_before_store_io_and_compares_the_live_result(self) -> None:
        order: list[str] = []
        store = _OrderedStore(order)
        for doc_id, text in _DOCUMENTS.items():
            store.add(doc_id, text)
        session = _session(RunMode.VERIFY)
        session.admit_verify_call.side_effect = lambda **_: order.append("admit")
        session.verify_call.side_effect = lambda **_: order.append("verify")
        provider, recorder = _provider(store, session=session)
        _search(provider, "refunds")
        assert order == ["admit", "query", "verify"]
        kwargs = session.verify_call.call_args.kwargs
        assert kwargs["current_call_id"] == "call-1"
        assert kwargs["live_status"] is CallStatus.SUCCESS
        assert kwargs["live_response_data"] == recorder.calls[0]["response_data"].to_dict()


class TestReadiness:
    def test_counts_a_ready_collection_under_the_operation(self) -> None:
        provider, recorder = _provider(_store())
        readiness = _preflight(provider)
        assert (readiness.reachable, readiness.count) == (True, 3)
        (call,) = recorder.calls
        assert call["operation_id"] == "operation-1"
        assert call["call_index"] == 0
        assert call["request_data"].to_dict()["operation"] == "readiness_inspect"
        assert call["response_data"].to_dict() == {
            "collection_exists": True,
            "cosine": True,
            "dimensions": 256,
            "embedding": _EMBEDDER.fingerprint,
            "embedding_description": "hashing, 256 dimensions",
            "foreign_count": 0,
            "point_count": 3,
        }

    def test_missing_and_empty_collections_report_no_usable_count(self) -> None:
        missing, _recorder = _provider(MemoryVectorStore(_EMBEDDER, exists=False))
        assert _preflight(missing).count is None
        empty, _recorder = _provider(MemoryVectorStore(_EMBEDDER))
        assert _preflight(empty).count == 0

    @pytest.mark.parametrize(
        ("store_factory", "message"),
        [
            pytest.param(lambda: MemoryVectorStore(_EMBEDDER, dimensions=128), "128-dimension", id="dimensions"),
            pytest.param(lambda: _store_with_foreign_point(), "different embedding", id="foreign-points"),
            pytest.param(
                lambda: MemoryVectorStore(
                    _EMBEDDER,
                    identity=openai_compatible_identity(
                        OpenAICompatibleVectorsConfig(provider="openai_compatible", model="m", dimensions=256)
                    ),
                ),
                "built with openai_compatible model 'm', 256 dimensions; this configuration uses hashing, 256 dimensions",
                id="another-model-same-size",
            ),
        ],
    )
    def test_a_mismatched_collection_is_refused(self, store_factory: Any, message: str) -> None:
        provider, recorder = _provider(store_factory())
        with pytest.raises(RetrievalError, match=message):
            _preflight(provider)
        assert recorder.calls[0]["status"] is CallStatus.SUCCESS

    def test_an_unreadable_store_records_an_error_call(self) -> None:
        store = _store()
        store.error = LocalVectorStoreError("locked", retryable=False)
        provider, recorder = _provider(store)
        with pytest.raises(RetrievalError, match="unreadable"):
            _preflight(provider)
        assert recorder.calls[0]["status"] is CallStatus.ERROR

    def test_replay_readiness_restores_the_recorded_state_without_the_store(self) -> None:
        live, live_recorder = _provider(_store())
        _preflight(live)
        session = _session(RunMode.REPLAY)
        session.replay_call.return_value = _evidence(live_recorder.calls[0])
        replay, recorder = _provider(None, session=session)
        assert _preflight(replay).count == 3
        assert recorder.calls[0]["source_call_id"] == "source-call-1"
        assert recorder.calls[0]["call_index"] == 0

    def test_replay_readiness_with_malformed_evidence_is_an_integrity_failure(self) -> None:
        session = _session(RunMode.REPLAY)
        session.replay_call.return_value = ReplayCallEvidence(
            source_call_id="s",
            status=CallStatus.SUCCESS,
            response_data={
                "collection_exists": True,
                "cosine": True,
                "dimensions": -1,
                "embedding": _EMBEDDER.fingerprint,
                "embedding_description": "hashing, 256 dimensions",
                "foreign_count": 0,
                "point_count": 3,
            },
            error_data=None,
            latency_ms=1,
        )
        replay, _recorder = _provider(None, session=session)
        with pytest.raises(AuditIntegrityError):
            _preflight(replay)


def test_hashing_similarity_of_identical_text_is_one() -> None:
    vector = _EMBEDDER.embed(_DOCUMENTS["refunds"])
    assert vector is not None
    assert math.isclose(sum(value * value for value in vector), 1.0)
