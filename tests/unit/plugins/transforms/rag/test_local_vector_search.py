"""Local vector search transform: options, readiness and per-row retrieval over an in-memory store."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import FrameworkBugError, RuntimePreflightFailedError
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.plugin_audit_writer import PluginAuditWriterAdapter
from elspeth.plugins.infrastructure.clients.embedding import HashingEmbedder, HashingEmbeddingConfig
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import LocalVectorSearchProvider, LocalVectorStoreError, StoredPoint
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms.rag import local_vector_search as transform_module
from elspeth.plugins.transforms.rag.local_vector_search import LocalVectorSearchConfig, LocalVectorSearchTransform
from tests.fixtures.local_vector_store import MemoryVectorStore
from tests.fixtures.mock_audit import mock_audit_authority

_EMBEDDER = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=128))
_BASE: dict[str, Any] = {
    "output_prefix": "policy",
    "query_field": "question",
    "collection": "approved_documents",
    "persist_directory": "outputs/vector-store",
    "embedding": {"provider": "hashing", "dimensions": 128},
    "top_k": 2,
    "schema": {"mode": "observed"},
}


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._next = 0

    def allocate_call_index(self, state_id: str, *, member_token: object, work_item: object) -> int:
        self._next += 1
        return self._next - 1

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: object) -> int:
        return self.allocate_call_index(operation_id, member_token=None, work_item=None)

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(call_id=f"call-{len(self.calls)}")

    def record_operation_call(self, **kwargs: Any) -> SimpleNamespace:
        return self.record_call(**kwargs)


def _no_telemetry(event: object) -> None:
    del event


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryVectorStore:
    memory = MemoryVectorStore(_EMBEDDER)
    memory.add("refunds", "Refunds are paid within ten working days of approval.", title="Refunds")
    memory.add("passwords", "Passwords must be rotated every quarter.", title="Passwords")

    def open_store(connection: object, *, create: bool) -> MemoryVectorStore:
        # The search transform never creates a store.
        assert create is False
        return memory

    monkeypatch.setattr(transform_module, "open_local_vector_store", open_store)
    monkeypatch.setattr(transform_module, "check_local_vector_runtime", lambda: None)
    return memory


def _started(store: MemoryVectorStore, **overrides: Any) -> tuple[LocalVectorSearchTransform, _Recorder]:
    del store
    transform = LocalVectorSearchTransform({**_BASE, **overrides})
    recorder = _Recorder()
    ctx = SimpleNamespace(
        landscape=recorder, call_mode_session=None, run_id="run-1", telemetry_emit=_no_telemetry, rate_limit_registry=None
    )
    transform._searcher = transform._build_searcher(ctx)
    transform._on_start_called = True
    return transform, recorder


def _process(transform: LocalVectorSearchTransform, question: str) -> Any:
    authority = mock_audit_authority()
    ctx = SimpleNamespace(
        state_id="state-1",
        token=SimpleNamespace(token_id="token-1"),
        require_member_token=lambda: authority["member_token"],
        require_work_item=lambda: authority["work_item"],
    )
    return transform.process(PipelineRow({"question": question}, SchemaContract(mode="OBSERVED", fields=())), ctx)


def _preflight_ctx() -> SimpleNamespace:
    authority = mock_audit_authority()
    return SimpleNamespace(operation_id="op-1", require_coordination_token=lambda: authority["coordination_token"])


class TestOptions:
    def test_options_are_typed_and_flat(self) -> None:
        properties = LocalVectorSearchConfig.model_json_schema()["properties"]
        assert {"collection", "persist_directory", "embedding"} <= set(properties)
        assert "provider_config" not in properties

    def test_only_the_query_field_is_read_from_rows(self) -> None:
        transform = LocalVectorSearchTransform(LocalVectorSearchTransform.probe_config())
        assert transform.consumed_input_fields == frozenset({"rag_probe_query"})

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            pytest.param({"persist_directory": "a/../b"}, "'..'", id="traversal"),
            pytest.param({"collection": "no"}, "3-64", id="collection"),
            pytest.param({"embedding": {"provider": "onnx"}}, "hashing", id="embedding-provider"),
        ],
    )
    def test_invalid_options_are_refused_at_load(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(PluginConfigError, match=message):
            LocalVectorSearchTransform({**_BASE, **overrides})

    def test_is_not_web_selectable_without_an_operator_profile(self) -> None:
        assert LocalVectorSearchTransform.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
        assert LocalVectorSearchTransform.requires_runtime_preflight is True


class TestReadiness:
    def test_a_ready_collection_passes(self, store: MemoryVectorStore) -> None:
        transform, recorder = _started(store)
        transform.runtime_preflight(_preflight_ctx())
        assert recorder.calls[0]["operation_id"] == "op-1"

    def test_an_empty_collection_refuses_the_run(self, store: MemoryVectorStore) -> None:
        store.points.clear()
        transform, _recorder = _started(store)
        with pytest.raises(RuntimePreflightFailedError, match="is empty"):
            transform.runtime_preflight(_preflight_ctx())

    def test_a_collection_built_with_another_embedding_refuses_the_run(self, store: MemoryVectorStore) -> None:
        transform, _recorder = _started(store, embedding={"provider": "hashing", "dimensions": 256})
        with pytest.raises(RuntimePreflightFailedError, match="256"):
            transform.runtime_preflight(_preflight_ctx())

    def test_a_query_model_other_than_the_collection_s_refuses_the_run(self, store: MemoryVectorStore) -> None:
        # Same vector size, another embedding: the identity the collection recorded decides.
        embedding = {"provider": "openai_compatible", "endpoint": "https://e.example.com/v1", "model": "m", "dimensions": 128}
        transform, _recorder = _started(store, embedding=embedding)
        with pytest.raises(
            RuntimePreflightFailedError, match="built with hashing, 128 dimensions; this configuration uses openai_compatible model 'm'"
        ):
            transform.runtime_preflight(_preflight_ctx())

    def test_foreign_points_refuse_the_run(self, store: MemoryVectorStore) -> None:
        store.points["old"] = StoredPoint("old", "old text", "another-fingerprint", store.points["refunds"].vector, {})
        transform, _recorder = _started(store)
        with pytest.raises(RuntimePreflightFailedError, match="different embedding"):
            transform.runtime_preflight(_preflight_ctx())


class TestProcess:
    def test_a_row_gets_ranked_cited_context(self, store: MemoryVectorStore) -> None:
        transform, recorder = _started(store)
        result = _process(transform, "when are refunds paid")
        assert result.status == "success"
        row = result.row.to_dict()
        assert "Refunds are paid" in row["policy__rag_context"]
        assert row["policy__rag_count"] >= 1
        sources = json.loads(row["policy__rag_sources"])
        assert sources["sources"][0]["source_id"] == "refunds"
        assert [call["call_type"].value for call in recorder.calls] == ["vector"]

    def test_a_question_without_indexable_words_is_a_row_error(self, store: MemoryVectorStore) -> None:
        transform, recorder = _started(store)
        result = _process(transform, "what is the")
        assert result.status == "error"
        assert result.reason["reason"] == "retrieval_failed"
        assert result.reason["provider"] == "sqlite_vec_search"
        assert recorder.calls == []

    def test_the_searcher_is_the_local_provider(self, store: MemoryVectorStore) -> None:
        transform, _recorder = _started(store)
        assert isinstance(transform._searcher, LocalVectorSearchProvider)


def test_build_searcher_requires_landscape() -> None:
    transform = LocalVectorSearchTransform(_BASE)
    with pytest.raises(FrameworkBugError, match="requires landscape"):
        transform._build_searcher(
            SimpleNamespace(landscape=None, call_mode_session=None, run_id="run-1", telemetry_emit=_no_telemetry, rate_limit_registry=None)
        )


def _refuse_runtime() -> None:
    raise LocalVectorStoreError("this Python's sqlite3 module cannot load extensions", retryable=False)


def test_start_refuses_clearly_when_the_extension_cannot_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transform_module, "check_local_vector_runtime", _refuse_runtime)
    transform = LocalVectorSearchTransform(_BASE)
    with pytest.raises(RuntimeError, match="sqlite_vec_search cannot start: this Python's sqlite3 module cannot load extensions"):
        transform._build_searcher(
            SimpleNamespace(
                landscape=MagicMock(spec=PluginAuditWriterAdapter),
                call_mode_session=None,
                run_id="run-1",
                telemetry_emit=_no_telemetry,
                rate_limit_registry=None,
            )
        )


def test_replay_needs_no_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transform_module, "check_local_vector_runtime", _refuse_runtime)
    transform = LocalVectorSearchTransform(_BASE)
    session = SimpleNamespace(mode=RunMode.REPLAY)
    searcher = transform._build_searcher(
        SimpleNamespace(
            landscape=MagicMock(spec=PluginAuditWriterAdapter),
            call_mode_session=session,
            run_id="run-1",
            telemetry_emit=_no_telemetry,
            rate_limit_registry=None,
        )
    )
    searcher.close()


def test_build_searcher_does_not_open_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = MagicMock(side_effect=AssertionError("opened"))
    monkeypatch.setattr(transform_module, "open_local_vector_store", opener)
    monkeypatch.setattr(transform_module, "check_local_vector_runtime", lambda: None)
    transform = LocalVectorSearchTransform(_BASE)
    searcher = transform._build_searcher(
        SimpleNamespace(
            landscape=MagicMock(spec=PluginAuditWriterAdapter),
            call_mode_session=None,
            run_id="run-1",
            telemetry_emit=_no_telemetry,
            rate_limit_registry=None,
        )
    )
    searcher.close()
    opener.assert_not_called()
