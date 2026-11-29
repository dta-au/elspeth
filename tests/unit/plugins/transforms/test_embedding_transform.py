"""The embedding transform: options, one audited call per row, row errors and engine retry.

HTTP is intercepted with respx at the transport; nothing reaches a network.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from elspeth.contracts import CallType
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.plugins.infrastructure.clients.embedding import EmbeddingError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms.embedding import EmbeddingTransform
from tests.fixtures.mock_audit import mock_audit_authority
from tests.unit.plugins.infrastructure.clients.test_openai_compatible_embedding import _Recorder

_ENDPOINT = "https://embeddings.example.test/v1"
_KEY = "test-embedding-bearer-value"
_OPTIONS: dict[str, Any] = {
    "text_field": "body",
    "output_field": "body_vector",
    "embedding": {"provider": "openai_compatible", "endpoint": _ENDPOINT, "model": "text-embedding-test", "dimensions": 4, "api_key": _KEY},
    "schema": {"mode": "observed"},
}


@pytest.fixture(autouse=True)
def _fingerprint_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-material")  # secret-scan: allow-this-line


def _started(**overrides: Any) -> tuple[EmbeddingTransform, _Recorder]:
    transform = EmbeddingTransform({**_OPTIONS, **overrides})
    recorder = _Recorder()
    transform.on_start(
        SimpleNamespace(
            landscape=recorder, run_id="run-1", telemetry_emit=lambda event: None, rate_limit_registry=None, call_mode_session=None
        )
    )
    return transform, recorder


def _process(transform: EmbeddingTransform, row: dict[str, object]) -> Any:
    authority = mock_audit_authority()
    ctx = SimpleNamespace(
        state_id="state-1",
        token=SimpleNamespace(token_id="token-1"),
        require_member_token=lambda: authority["member_token"],
        require_work_item=lambda: authority["work_item"],
    )
    return transform.process(PipelineRow(row, SchemaContract(mode="OBSERVED", fields=())), ctx)


def _vector(values: list[object]) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"index": 0, "embedding": values}]})


class TestOptions:
    def test_is_operator_configured_only(self) -> None:
        assert EmbeddingTransform.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED

    def test_reads_the_text_field_and_creates_the_vector_field(self) -> None:
        transform = EmbeddingTransform(_OPTIONS)
        assert transform.declared_string_input_fields == frozenset({"body"})
        assert transform.declared_output_fields == frozenset({"body_vector"})
        assert [(field.name, field.field_type) for field in transform.created_output_fields()] == [("body_vector", "any")]

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            pytest.param({"output_field": "body"}, "must differ", id="same-field"),
            pytest.param({"embedding": {"provider": "hashing", "dimensions": 64}}, "openai_compatible", id="no-hashing"),
            pytest.param(
                {"embedding": {**_OPTIONS["embedding"], "endpoint": "http://embeddings.example.test/v1"}}, "endpoint", id="plain-http"
            ),
        ],
    )
    def test_invalid_options_are_refused_at_load(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(PluginConfigError, match=message):
            EmbeddingTransform({**_OPTIONS, **overrides})


class TestProcess:
    @respx.mock
    def test_a_row_gains_its_vector_from_one_audited_call(self) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=_vector([0.5, -0.25, 0, 1]))
        transform, recorder = _started()
        result = _process(transform, {"doc_id": "d1", "body": "refunds are paid"})
        assert result.status == "success"
        assert result.row.to_dict()["body_vector"] == [0.5, -0.25, 0.0, 1.0]
        assert result.row.to_dict()["body"] == "refunds are paid"
        assert [call["call_type"] for call in recorder.calls] == [CallType.HTTP]
        assert _KEY not in str(recorder.calls[0]["request_data"])

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            pytest.param({"doc_id": "d1"}, "missing_field", id="missing"),
            pytest.param({"body": 7}, "type_mismatch", id="not-text"),
            pytest.param({"body": "   "}, "invalid_input", id="blank"),
            pytest.param({"body": "x" * 9000}, "invalid_input", id="over-long"),
        ],
    )
    def test_unusable_text_fails_the_row_without_a_call(self, row: dict[str, object], reason: str) -> None:
        transform, recorder = _started()
        result = _process(transform, row)
        assert result.status == "error"
        assert result.reason["reason"] == reason
        assert result.retryable is False
        assert recorder.calls == []

    @respx.mock
    @pytest.mark.parametrize(
        ("response", "reason"),
        [
            pytest.param(_vector([0.5, 0.5]), "malformed_response", id="wrong-length"),
            pytest.param(_vector([0, 0, 0, 0]), "malformed_response", id="zero-vector"),
            pytest.param(httpx.Response(400, json={"error": "bad"}), "api_call_failed", id="client-error"),
        ],
    )
    def test_a_bad_response_fails_the_row(self, response: httpx.Response, reason: str) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=response)
        transform, recorder = _started()
        result = _process(transform, {"body": "refunds are paid"})
        assert result.status == "error"
        assert result.reason["reason"] == reason
        assert result.retryable is False
        assert "refunds are paid" not in str(result.reason)
        assert len(recorder.calls) == 1

    @respx.mock
    @pytest.mark.parametrize("response", [httpx.Response(503, json={}), httpx.Response(429, json={})])
    def test_a_transient_failure_is_raised_for_the_engine_to_retry(self, response: httpx.Response) -> None:
        respx.post(f"{_ENDPOINT}/embeddings").mock(return_value=response)
        transform, _recorder = _started()
        with pytest.raises(EmbeddingError) as raised:
            _process(transform, {"body": "refunds are paid"})
        assert raised.value.retryable is True

    def test_process_before_start_is_a_framework_bug(self) -> None:
        with pytest.raises(RuntimeError, match="before on_start"):
            _process(EmbeddingTransform(_OPTIONS), {"body": "refunds"})
