"""The OpenAI-compatible embedder: operator config, audited calls and the Tier-3 response boundary.

HTTP is intercepted with respx at the transport, so every call runs through the
real ``AuditedHTTPClient``; nothing reaches a network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx
from pydantic import TypeAdapter, ValidationError

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.plugins.infrastructure.clients.embedding import (
    EmbeddingConfig,
    EmbeddingError,
    HashingEmbedder,
    HashingEmbeddingConfig,
    OpenAICompatibleEmbedder,
    OpenAICompatibleEmbeddingConfig,
    OpenAICompatibleVectorsConfig,
    openai_compatible_identity,
)
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import LocalVectorSearchProvider, StoredHit
from tests.fixtures.local_vector_store import MemoryVectorStore

_ENDPOINT = "https://embeddings.example.test/v1"
_KEY = "test-embedding-bearer-value"
_DIMENSIONS = 4
_MEMBER_TOKEN = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1).membership
_WORK_ITEM = Mock(spec=TokenWorkItem)


@dataclass
class _Recorder:
    allocated: list[str | None] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str | None, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        self.allocated.append(state_id)
        return len(self.allocated) - 1

    def record_call(self, **call: Any) -> SimpleNamespace:
        self.calls.append(call)
        return SimpleNamespace(call_id=f"call-{len(self.calls)}", request_ref=None, response_ref=None)


@pytest.fixture(autouse=True)
def _fingerprint_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # Authenticated calls fingerprint the bearer header for the audit trail.
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-material")  # secret-scan: allow-this-line


def _config(**overrides: Any) -> OpenAICompatibleEmbeddingConfig:
    options: dict[str, Any] = {
        "provider": "openai_compatible",
        "endpoint": _ENDPOINT,
        "model": "text-embedding-test",
        "dimensions": _DIMENSIONS,
        "api_key": _KEY,
    }
    options.update(overrides)
    return OpenAICompatibleEmbeddingConfig.model_validate(options)


def _embedder(recorder: _Recorder, **overrides: Any) -> OpenAICompatibleEmbedder:
    return OpenAICompatibleEmbedder(
        _config(**overrides), execution=recorder, run_id="run-1", telemetry_emit=lambda event: None, limiter=None, call_mode_session=None
    )


def _embed(embedder: OpenAICompatibleEmbedder, text: str = "when are refunds paid") -> tuple[float, ...] | None:
    return embedder.embed(text, state_id="state-1", member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM)


def _body(vector: list[object], **extra: object) -> dict[str, object]:
    return {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": vector, **extra}], "model": "text-embedding-test"}


class TestConfig:
    def test_there_is_no_default_embedding_source(self) -> None:
        with pytest.raises(ValidationError):
            TypeAdapter(EmbeddingConfig).validate_python({"dimensions": 512})

    def test_the_provider_selects_the_model(self) -> None:
        parsed = TypeAdapter(EmbeddingConfig).validate_python(
            {"provider": "openai_compatible", "endpoint": _ENDPOINT, "model": "m", "dimensions": 8}
        )
        assert type(parsed) is OpenAICompatibleEmbeddingConfig

    @pytest.mark.parametrize(
        ("endpoint", "accepted"),
        [
            ("https://embeddings.example.test/v1", True),
            ("http://127.0.0.1:11434/v1", True),
            ("http://embeddings.example.test/v1", False),
            ("https://embeddings.example.test/v1?key=1", False),
            ("https://user:pass@embeddings.example.test/v1", False),
        ],
    )
    def test_the_endpoint_is_https_or_loopback_http(self, endpoint: str, accepted: bool) -> None:
        if accepted:
            assert _config(endpoint=endpoint).endpoint == endpoint
        else:
            with pytest.raises(ValidationError):
                _config(endpoint=endpoint)

    def test_the_key_is_not_in_the_repr_and_unknown_options_are_refused(self) -> None:
        assert _KEY not in repr(_config())
        with pytest.raises(ValidationError):
            _config(base_url="https://elsewhere.example.test")

    def test_the_fingerprint_names_the_model_and_size_but_not_the_endpoint_or_key(self) -> None:
        base = openai_compatible_identity(_config()).fingerprint
        assert openai_compatible_identity(_config(endpoint="https://other.example.test/v1", api_key="other")).fingerprint == base
        assert openai_compatible_identity(_config(model="another-model")).fingerprint != base
        assert openai_compatible_identity(_config(dimensions=8)).fingerprint != base

    def test_the_index_sink_declaration_of_the_same_model_has_the_same_identity(self) -> None:
        declared = OpenAICompatibleVectorsConfig(provider="openai_compatible", model="text-embedding-test", dimensions=_DIMENSIONS)
        assert openai_compatible_identity(declared) == openai_compatible_identity(_config())
        with pytest.raises(ValidationError):
            OpenAICompatibleVectorsConfig.model_validate(
                {"provider": "openai_compatible", "model": "m", "dimensions": 4, "endpoint": _ENDPOINT}
            )


class TestCall:
    @respx.mock
    def test_one_audited_call_returns_the_checked_vector(self) -> None:
        route = respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(200, json=_body([0.5, -0.25, 0, 1])))
        recorder = _Recorder()
        assert _embed(_embedder(recorder)) == (0.5, -0.25, 0.0, 1.0)
        sent = route.calls.last.request
        assert json.loads(sent.content) == {"encoding_format": "float", "input": ["when are refunds paid"], "model": "text-embedding-test"}
        assert sent.headers["Authorization"] == f"Bearer {_KEY}"
        (call,) = recorder.calls
        assert (call["call_type"], call["status"]) == (CallType.HTTP, CallStatus.SUCCESS)
        assert _KEY not in str(call["request_data"])

    @respx.mock
    def test_send_dimensions_asks_for_the_configured_length(self) -> None:
        route = respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(200, json=_body([1, 0, 0, 0])))
        _embed(_embedder(_Recorder(), send_dimensions=True))
        assert json.loads(route.calls.last.request.content)["dimensions"] == _DIMENSIONS

    def test_blank_text_makes_no_call(self) -> None:
        recorder = _Recorder()
        assert _embed(_embedder(recorder), "   ") is None
        assert recorder.calls == []

    def test_text_over_the_limit_fails_without_a_call_and_is_not_cut(self) -> None:
        recorder = _Recorder()
        with pytest.raises(EmbeddingError, match="max_input_chars") as raised:
            _embed(_embedder(recorder, max_input_chars=5), "refunds are paid")
        assert raised.value.retryable is False
        assert recorder.calls == []

    @respx.mock
    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            (_body([0.5, 0.5, 0.5]), "has 3 values; the configuration expects 4"),
            (_body([0.5, "0.5", 0.5, 0.5]), "non-numeric"),
            (_body([0.5, True, 0.5, 0.5]), "non-numeric"),
            (_body([0, 0, 0, 0]), "zero vector"),
            (_body([0.5, 0.5, 0.5, 0.5], index=1), "another input"),
            ({"data": []}, "exactly one result"),
            ({"data": [{"embedding": [1, 0, 0, 0]}, {"embedding": [1, 0, 0, 0]}]}, "exactly one result"),
            ({"error": "busy"}, "exactly one result"),
            ([1, 2, 3], "exactly one result"),
            ({"data": [{"vector": [1, 0, 0, 0]}]}, "no vector"),
        ],
    )
    def test_a_malformed_response_is_refused_at_the_boundary(self, body: object, reason: str) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(200, json=body))
        recorder = _Recorder()
        with pytest.raises(EmbeddingError, match=reason) as raised:
            _embed(_embedder(recorder))
        assert raised.value.retryable is False
        # The call is in the audit trail even though its response was refused.
        assert len(recorder.calls) == 1

    @respx.mock
    @pytest.mark.parametrize(
        ("raw", "reason"),
        [
            (b'{"data":[{"embedding":[NaN,1,1,1]}]}', "not valid JSON"),
            (b'{"data":[{"embedding":[1e999,1,1,1]}]}', "not valid JSON"),
            (b'{"data":[{"embedding":[1,1,1,1],"embedding":[2,2,2,2]}]}', "not valid JSON"),
            (b"not json", "not valid JSON"),
            (b'{"data":[{"embedding":[1' + b"0" * 400 + b",1,1,1]}]}", "non-finite"),
        ],
    )
    def test_non_finite_values_duplicate_keys_and_non_json_are_refused(self, raw: bytes, reason: str) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(
            return_value=httpx.Response(200, content=raw, headers={"Content-Type": "application/json"})
        )
        with pytest.raises(EmbeddingError, match=reason) as raised:
            _embed(_embedder(_Recorder()))
        assert raised.value.retryable is False

    @respx.mock
    @pytest.mark.parametrize(("status", "retryable"), [(429, True), (503, True), (400, False), (401, False)])
    def test_an_error_status_says_whether_a_retry_can_help(self, status: int, retryable: bool) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(status, json={"error": {"message": "no"}}))
        with pytest.raises(EmbeddingError, match=f"HTTP {status}") as raised:
            _embed(_embedder(_Recorder()))
        assert raised.value.retryable is retryable

    @respx.mock
    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_a_redirect_is_refused_and_never_followed(self, status: int) -> None:
        # respx intercepts below the shipped client (deadline_bound_client), so this
        # exercises its own redirect setting: following would reach the other host.
        elsewhere = "https://elsewhere.example.test/v1/embeddings"
        origin = respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(status, headers={"Location": elsewhere}))
        followed = respx.route(host="elsewhere.example.test").mock(return_value=httpx.Response(200, json=_body([1, 0, 0, 0])))
        recorder = _Recorder()
        with pytest.raises(EmbeddingError, match=f"redirect \\(HTTP {status}\\)") as raised:
            _embed(_embedder(recorder))
        assert (raised.value.retryable, raised.value.status_code) == (False, status)
        assert origin.call_count == 1
        assert not followed.called
        # The only request sent went to the configured endpoint, so the key went nowhere else.
        assert [call.request.url.host for call in respx.calls] == ["embeddings.example.test"]
        (call,) = recorder.calls
        assert call["status"] == CallStatus.ERROR

    @respx.mock
    def test_a_timeout_is_retryable(self) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(side_effect=httpx.ConnectTimeout("slow"))
        with pytest.raises(EmbeddingError, match="timed out") as raised:
            _embed(_embedder(_Recorder()))
        assert raised.value.retryable is True


class TestSearchWithTheHTTPEmbedder:
    def _searcher(self, recorder: _Recorder, store: MemoryVectorStore, embedder: OpenAICompatibleEmbedder) -> LocalVectorSearchProvider:
        return LocalVectorSearchProvider(
            collection="approved_documents",
            embedder=embedder,
            open_store=lambda: store,
            provider_label="sqlite_vec_search",
            execution=recorder,
        )

    @respx.mock
    def test_the_embedding_call_is_recorded_before_the_search_call(self) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(200, json=_body([1, 0, 0, 0])))
        recorder = _Recorder()
        embedder = _embedder(recorder)
        store = _FixedHitStore(embedder.fingerprint)
        chunks = self._searcher(recorder, store, embedder).search(
            "refunds", 3, 0.0, state_id="state-1", token_id=None, member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM
        )
        assert [chunk.source_id for chunk in chunks] == ["refunds"]
        assert store.queried == [(1.0, 0.0, 0.0, 0.0)]
        assert [call["call_type"] for call in recorder.calls] == [CallType.HTTP, CallType.VECTOR]
        assert [call["call_index"] for call in recorder.calls] == [0, 1]

    @respx.mock
    def test_an_embedding_failure_is_a_row_error_with_its_retryability(self) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=httpx.Response(503, json={}))
        recorder = _Recorder()
        embedder = _embedder(recorder)
        store = _FixedHitStore(embedder.fingerprint)
        with pytest.raises(RetrievalError, match="query embedding failed") as raised:
            self._searcher(recorder, store, embedder).search(
                "refunds", 3, 0.0, state_id="state-1", token_id=None, member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM
            )
        assert raised.value.retryable is True
        assert store.queried == []
        assert [call["call_type"] for call in recorder.calls] == [CallType.HTTP]


class _FixedHitStore(MemoryVectorStore):
    """Returns one hit built by the HTTP embedder, and records the query vectors it was given."""

    def __init__(self, fingerprint: str) -> None:
        super().__init__(HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=64)), dimensions=_DIMENSIONS)
        self._fingerprint = fingerprint
        self.queried: list[tuple[float, ...]] = []

    def query(self, vector: tuple[float, ...], limit: int) -> tuple[list[StoredHit], list[dict[str, object]]]:
        self.queried.append(vector)
        hit = StoredHit(
            doc_id="refunds", document="Refunds are paid in ten days.", embedding=self._fingerprint, similarity=0.9, metadata={}
        )
        return [hit], []
