"""Unit tests for the azure_document_intelligence transform."""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx

import elspeth.plugins.transforms.azure.analyze_lro as analyze_lro_module
from elspeth.contracts import CallStatus, CallType, Determinism
from elspeth.contracts.call_data import HTTPCallResponse
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.engine.executors.declared_output_types import verify_produced_output_types
from elspeth.plugins.infrastructure.clients.http import HTTPResponseBodyRefused, ResponseClassifier
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit
from elspeth.plugins.transforms.azure.document_intelligence import (
    AzureDocumentIntelligence,
    AzureDocumentIntelligenceConfig,
)
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context

_ENDPOINT = "https://test.cognitiveservices.azure.com"
OP = f"{_ENDPOINT}/documentintelligence/documentModels/prebuilt-layout/analyzeResults/abc?api-version=2024-11-30"

BASE = {
    "endpoint": _ENDPOINT,
    "api_key": "k",
    "model_id": "prebuilt-layout",
    "source_mode": "url",
    "source_field": "doc_url",
    "content_field": "di_content",
    "schema": {"mode": "observed"},
}


# ── Config tests ───────────────────────────────────────────────────────────


def _cfg(**overrides: Any) -> AzureDocumentIntelligenceConfig:
    data = {**BASE, **overrides}
    return AzureDocumentIntelligenceConfig.from_dict(data, plugin_name="azure_document_intelligence")


def test_valid_minimal_config() -> None:
    cfg = _cfg()
    assert cfg.api_version == "2024-11-30"
    assert cfg.output_content_format == "text"
    assert cfg.max_capacity_retry_seconds == 300
    assert cfg.configured_output_fields() == {}
    assert cfg.all_output_field_names() == ["di_content"]


def test_rejects_http_endpoint() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(endpoint="http://di.cognitiveservices.azure.com")


def test_rejects_non_azure_document_intelligence_endpoint() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(endpoint="https://attacker.example")


def test_accepts_sovereign_azure_document_intelligence_endpoint() -> None:
    assert _cfg(endpoint="https://di.cognitiveservices.azure.us").endpoint == "https://di.cognitiveservices.azure.us"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://australiaeast.api.cognitive.microsoft.com",
        "https://usgovvirginia.api.cognitive.microsoft.us",
        "https://chinaeast2.api.cognitive.azure.cn",
    ],
)
def test_accepts_regional_azure_document_intelligence_endpoint(endpoint: str) -> None:
    assert _cfg(endpoint=endpoint).endpoint == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://evilcognitiveservices.azure.com",
        "https://di.cognitiveservices.azure.com.attacker.example",
    ],
)
def test_rejects_azure_suffix_confusion_endpoint(endpoint: str) -> None:
    with pytest.raises(PluginConfigError):
        _cfg(endpoint=endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://di.cognitiveservices.azure.com:8443",
        "https://di.cognitiveservices.azure.com/documentintelligence",
        "https://di.cognitiveservices.azure.com?redirect=https://attacker.example",
        "https://di.cognitiveservices.azure.com#attacker.example",
    ],
)
def test_rejects_non_origin_azure_document_intelligence_endpoint(endpoint: str) -> None:
    with pytest.raises(PluginConfigError):
        _cfg(endpoint=endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://di.cognitiveservices.azure.com:443",
        "https://di.cognitiveservices.azure.com/",
    ],
)
def test_accepts_origin_only_https_variants(endpoint: str) -> None:
    assert _cfg(endpoint=endpoint).endpoint == endpoint


def test_rejects_empty_api_key() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(api_key="   ")


def test_rejects_unknown_api_version() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(api_version="2023-07-31")


def test_rejects_bad_model_id() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(model_id="bad/model id")


def test_requires_at_least_one_output() -> None:
    data = {key: value for key, value in BASE.items() if key != "content_field"}
    with pytest.raises(PluginConfigError):
        AzureDocumentIntelligenceConfig.from_dict(data, plugin_name="azure_document_intelligence")


def test_rejects_duplicate_output_field_names() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(content_field="dup", extract={"tables": "dup"})


def test_query_fields_requires_feature() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(query_fields=["Total"])


def test_query_fields_feature_requires_list() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(features=["queryFields"])


def test_unknown_feature_rejected() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(features=["nope"])


def test_rejects_bad_pages_pattern() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(pages="1;2")


def test_accepts_good_pages_pattern() -> None:
    assert _cfg(pages="1-3,5,7-9").pages == "1-3,5,7-9"


def test_rejects_poll_max_below_interval() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(poll_interval_seconds=5.0, poll_max_interval_seconds=1.0)


def test_rejects_bad_string_index_type() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(string_index_type="bogus")


def test_rejects_bad_source_mode() -> None:
    with pytest.raises(PluginConfigError):
        _cfg(source_mode="ftp")


def test_base64_mode_and_extract_fields() -> None:
    cfg = _cfg(
        source_mode="base64",
        source_field="doc_b64",
        extract={"tables": "di_tables", "key_value_pairs": "di_kv"},
    )
    assert cfg.configured_output_fields() == {"tables": "di_tables", "keyValuePairs": "di_kv"}
    assert set(cfg.all_output_field_names()) == {"di_content", "di_tables", "di_kv"}


# ── Transform metadata ─────────────────────────────────────────────────────


def _transform(**overrides: Any) -> AzureDocumentIntelligence:
    return AzureDocumentIntelligence({**BASE, **overrides})


def test_transform_metadata_and_declared_fields() -> None:
    t = _transform(extract={"tables": "di_tables"}, page_count_field="di_pages")
    assert t.name == "azure_document_intelligence"
    assert t.determinism is Determinism.EXTERNAL_CALL
    assert t.passes_through_input is True
    assert t.declared_output_fields == frozenset({"di_content", "di_tables", "di_pages"})


def test_probe_config_instantiates() -> None:
    AzureDocumentIntelligence(AzureDocumentIntelligence.probe_config())


def test_output_schema_admits_created_fields_under_fixed_schema() -> None:
    """The output contract must not forbid the field it creates (elspeth-97487736ca).

    Under mode: fixed the output model is extra='forbid'; if di_content lands
    only in guaranteed_fields and never in the declared fields, every emitted
    row fails the post-emission output-schema check against the transform's
    own contract.
    """
    t = _transform(schema={"mode": "fixed", "fields": ["doc_id: str", "doc_url: str"]})
    assert "di_content" in t.output_schema.model_fields
    validated = t.output_schema.model_validate(
        {"doc_id": "a", "doc_url": "https://docs.example/d.pdf", "di_content": "text"},
        strict=True,
    )
    assert validated.di_content == "text"


# ── source_field must name an arriving column, not a created one ───────────
#
# source_field is read to locate the document and the analysis results are
# written back onto the same row, so pointing it at an output target makes the
# transform overwrite the column it reads. Nothing downstream catches it: the
# executor's collision check compares declared_output_fields against the input
# keys OF THE ROW, so it fires only once a row carries the column, and under
# mode: observed there is no declared field for DAG validation to carry
# (elspeth-09dc6407f1).


def test_source_field_naming_the_content_target_is_rejected() -> None:
    with pytest.raises(PluginConfigError, match="source_field names 'di_content', which azure_document_intelligence itself creates"):
        _transform(source_field="di_content")


def test_source_field_naming_an_extract_facet_target_is_rejected() -> None:
    with pytest.raises(PluginConfigError, match="source_field names 'di_tables', which azure_document_intelligence itself creates"):
        _transform(source_field="di_tables", extract={"tables": "di_tables"})


def test_the_error_names_the_offending_value_and_the_plugin() -> None:
    with pytest.raises(PluginConfigError) as excinfo:
        _transform(source_field="di_pages", page_count_field="di_pages")

    message = str(excinfo.value)
    assert "source_field names 'di_pages', which azure_document_intelligence itself creates" in message
    assert "Point source_field at a column that ARRIVES on the row" in message


def test_a_source_field_naming_an_arriving_column_still_constructs() -> None:
    transform = _transform()

    assert transform.declared_input_fields == frozenset({"doc_url"})


def test_process_raises_use_accept() -> None:
    t = _transform()
    with pytest.raises(NotImplementedError):
        t.process(Mock(spec_set=PipelineRow), Mock(spec_set=["state_id", "token"]))


# ── Credential + URL construction (R12) ────────────────────────────────────


def test_default_request_headers_carry_api_key() -> None:
    assert _transform()._default_request_headers() == {"Ocp-Apim-Subscription-Key": "k"}


def test_analyze_url_includes_overload_and_params() -> None:
    t = _transform(
        output_content_format="markdown",
        pages="1-2",
        locale="en-US",
        features=["ocrHighResolution", "queryFields"],
        query_fields=["Total", "VendorName"],
    )
    url = t._analyze_url()
    assert url.startswith(f"{_ENDPOINT}/documentintelligence/documentModels/prebuilt-layout:analyze?")
    assert "_overload=analyzeDocument" in url
    assert "api-version=2024-11-30" in url
    assert "outputContentFormat=markdown" in url
    assert "pages=1-2" in url or "pages=1-2".replace("-", "-") in url
    assert "locale=en-US" in url
    assert "stringIndexType=textElements" in url
    assert "features=ocrHighResolution%2CqueryFields" in url
    assert "queryFields=Total%2CVendorName" in url


def test_get_http_client_builds_real_client_with_header_and_cap() -> None:
    t = _transform()
    t._recorder = Mock(spec_set=ExecutionRepository)
    t._run_id = "run-1"
    client = t._get_http_client("state-1", ctx=make_context(run_id="run-1"))
    try:
        assert client._default_headers["Ocp-Apim-Subscription-Key"] == "k"
        assert client._max_response_body_bytes == 50_000_000
    finally:
        client.close()


# ── LRO fake-client harness ────────────────────────────────────────────────


class _Resp(httpx.Response):
    def __init__(self, status_code: int, *, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> None:
        super().__init__(
            status_code, headers=headers, content=json.dumps(body if body is not None else {}), request=httpx.Request("GET", OP)
        )


class _FakeClient:
    """Scripted client: pops post_resps then get_resps; tracks get calls."""

    def __init__(self, post_resps: list[Any] | Any, get_resps: list[Any]) -> None:
        self._post_resps = post_resps if isinstance(post_resps, list) else [post_resps]
        self._get_resps = list(get_resps)
        self.get_calls = 0
        self.posts: list[tuple[Any, Any]] = []
        self.closed = False

    def post(
        self, url: str, *, response_classifier: ResponseClassifier, json: Any = None, audit_json: Any = None, timeout: float | None = None
    ) -> Any:
        del url, timeout, response_classifier
        self.posts.append((json, audit_json))
        return self._post_resps.pop(0)

    def get(self, url: str, *, response_classifier: ResponseClassifier, timeout: float | None = None) -> Any:
        del url, timeout, response_classifier
        self.get_calls += 1
        return self._get_resps.pop(0)

    def close(self) -> None:
        self.closed = True


def _row(url: str = "https://x/y.pdf", field: str = "doc_url") -> PipelineRow:
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract(
                normalized_name=field,
                original_name=field,
                python_type=str,
                required=False,
                source="inferred",
                nullable=False,
            ),
        ),
        locked=True,
    )
    return PipelineRow({field: url}, contract)


def _t_for_lro(**overrides: Any) -> AzureDocumentIntelligence:
    return AzureDocumentIntelligence({**BASE, **overrides})


def _run_with_fake(t: AzureDocumentIntelligence, fake: _FakeClient, row: PipelineRow | None = None) -> Any:
    row = row if row is not None else _row()
    t._poll_interval_seconds = 0.0
    t._poll_max_interval_seconds = 0.0
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        return t._process_single_with_state(row, "s1", ctx=make_context(), token_id=None)
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)


def _live_limit(elapsed: Callable[[], float]) -> RowTimeLimit:
    return RowTimeLimit(elapsed, session=None, state_id="s1", call_type=CallType.HTTP)


def _poll_or_failure(t: AzureDocumentIntelligence, *args: Any, **kwargs: Any) -> Any:
    """Call ``_poll`` directly; a row failure it raises comes back as the error result."""
    try:
        return t._poll(*args, **kwargs)
    except analyze_lro_module._RowFailed as failed:
        return failed.result


def _post_202() -> _Resp:
    return _Resp(202, headers={"operation-location": OP})


# ── LRO happy path + enrichment ────────────────────────────────────────────


def test_lro_happy_path_enriches() -> None:
    t = _t_for_lro(extract={"tables": "di_tables"}, page_count_field="di_pages")
    done = _Resp(
        200,
        body={
            "status": "succeeded",
            "analyzeResult": {"modelId": "prebuilt-layout", "content": "# Doc", "tables": [{"rowCount": 2}], "pages": [{}, {}]},
        },
    )
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(200, body={"status": "running"}), done]))
    assert result.status == "success"
    out = result.row.to_dict()
    assert out["di_content"] == "# Doc"
    assert out["di_tables"] == [{"rowCount": 2}]
    assert out["di_pages"] == 2
    assert out["doc_url"] == "https://x/y.pdf"
    # ADR-050: the content and page count carry the plugin's concrete types and
    # the engine's value check passes on the real emission; a facet list is ``any``.
    declared = {name: contract.python_type for name, contract in t._stamped_output_field_contracts().items()}
    assert {name: declared[name] for name in ("di_content", "di_pages", "di_tables")} == {
        "di_content": str,
        "di_pages": int,
        "di_tables": object,
    }
    verify_produced_output_types(transform=t, input_row=_row(), emitted_rows=[result.row])


def test_success_reason_metadata() -> None:
    t = _t_for_lro()
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"modelId": "prebuilt-layout", "content": "x", "pages": [{}]}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    meta = result.success_reason["metadata"]
    assert meta["model_id"] == "prebuilt-layout"
    assert meta["api_version"] == "2024-11-30"
    assert meta["operation_id"] == "abc"
    assert meta["page_count"] == 1
    assert meta["result_status"] == "succeeded"


def test_facet_absent_emits_empty_container() -> None:
    t = _t_for_lro(extract={"tables": "di_tables"})
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x"}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.status == "success"
    assert result.row.to_dict()["di_tables"] == []


# ── Error paths (R10) ──────────────────────────────────────────────────────


def test_missing_source_field() -> None:
    t = _t_for_lro()
    empty = PipelineRow({}, _row().contract)
    result = _run_with_fake(t, _FakeClient([], []), row=empty)
    assert result.reason["reason"] == "missing_field"


def test_non_string_source_field() -> None:
    t = _t_for_lro()
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract(
                normalized_name="doc_url", original_name="doc_url", python_type=object, required=False, source="inferred", nullable=False
            ),
        ),
        locked=True,
    )
    bad = PipelineRow({"doc_url": 123}, contract)
    result = _run_with_fake(t, _FakeClient([], []), row=bad)
    assert result.reason["reason"] == "non_string_field"
    assert result.reason["actual_type"] == "int"


def test_invalid_url() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient([], []), row=_row(url="not-a-url"))
    assert result.reason["reason"] == "invalid_input"
    assert result.reason["error_type"] == "invalid_document_url"


def test_base64_too_large() -> None:
    t = _t_for_lro(source_mode="base64", source_field="doc_b64", max_base64_chars=4)
    big = _row(url="AAAAAAAA", field="doc_b64")
    result = _run_with_fake(t, _FakeClient([], []), row=big)
    assert result.reason["reason"] == "invalid_input"
    assert result.reason["error_type"] == "base64_too_large"


def test_submit_non_202() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_Resp(400), []))
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == "submit_rejected"
    assert result.reason["status_code"] == 400


def test_missing_operation_location() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_Resp(202, headers={}), []))
    assert result.reason["reason"] == "operation_location_missing"


def test_operation_location_host_mismatch_suppresses_get() -> None:
    """Security (R13): a mismatched Operation-Location host must NOT be polled."""
    t = _t_for_lro()
    bad = "https://evil.example.com/x/analyzeResults/abc"
    fake = _FakeClient(_Resp(202, headers={"operation-location": bad}), [])
    result = _run_with_fake(t, fake)
    assert result.reason["reason"] == "operation_location_untrusted"
    assert fake.get_calls == 0  # api-key never sent to the attacker host


@respx.mock
@pytest.mark.parametrize("values", [(OP, OP), (f"{OP}, https://other.example/",), (f"{OP} https://other.example/",)])
def test_two_operation_locations_suppress_get(values: tuple[str, ...]) -> None:
    transform = _t_for_lro()
    recorder = Mock(spec=ExecutionRepository)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.record_call = Mock(spec_set=lambda *args, **kwargs: None)
    transform._recorder, transform._run_id, transform._telemetry_emit = recorder, "run-1", lambda _: None
    transform._poll_interval_seconds = 0.0
    submit = respx.post(url__regex=r".*").mock(
        return_value=httpx.Response(202, headers=[("operation-location", value) for value in values])
    )
    poll = respx.get(url__regex=r".*").mock(return_value=httpx.Response(500))
    result = transform._process_single_with_state(_row(), "s-two", ctx=make_context(run_id="run-1"), token_id=None)
    assert result.reason == {"reason": "operation_location_untrusted"}
    assert (submit.call_count, poll.call_count) == (1, 0)


@pytest.mark.parametrize("port", ["invalid", "65536", "-1"])
def test_operation_location_malformed_port_suppresses_get(port: str) -> None:
    """Malformed lazy port parsing fails closed before the API key can be sent."""
    t = _t_for_lro()
    bad = f"{_ENDPOINT}:{port}/x/analyzeResults/abc"
    fake = _FakeClient(_Resp(202, headers={"operation-location": bad}), [])

    result = _run_with_fake(t, fake)

    assert result.reason["reason"] == "operation_location_untrusted"
    assert fake.get_calls == 0


def test_poll_request_failed_non_capacity() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(404)]))
    assert result.reason["reason"] == "api_error"
    assert result.reason["error_type"] == "poll_request_failed"
    assert result.reason["status_code"] == 404


def test_analysis_failed_no_raw_message() -> None:
    t = _t_for_lro()
    failed = _Resp(200, body={"status": "failed", "error": {"code": "InvalidContent", "message": "secret detail leak"}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [failed]))
    assert result.reason["reason"] == "analysis_failed"
    assert result.reason.get("cause") == "InvalidContent"
    assert "secret detail leak" not in json.dumps(result.reason)


def test_poll_timeout() -> None:
    t = _t_for_lro()
    t._poll_timeout_seconds = -1.0  # force immediate timeout on first running poll
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(200, body={"status": "running"})]))
    assert isinstance(result, TransformResult)
    assert result.reason["reason"] == "poll_timeout"


def test_poll_deadline_expired_before_get_does_not_accept_success() -> None:
    t = _t_for_lro(poll_timeout_seconds=1.0)
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "late"}})])
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        result = _poll_or_failure(
            t,
            OP,
            "s1",
            token_id=None,
            ctx=make_context(),
            retry_after=None,
            limit=_live_limit(lambda: 2.0),
        )
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)

    assert isinstance(result, TransformResult)
    assert result.reason["reason"] == "poll_timeout"
    assert fake.get_calls == 0


def test_poll_deadline_expired_during_get_does_not_accept_success(monkeypatch: pytest.MonkeyPatch) -> None:
    t = _t_for_lro(poll_timeout_seconds=1.0)
    clock = [0.0]

    class _SlowGetClient(_FakeClient):
        def get(self, url: str, *, response_classifier: ResponseClassifier, timeout: float | None = None) -> Any:
            clock[0] = 2.0
            return super().get(url, timeout=timeout, response_classifier=response_classifier)

    fake = _SlowGetClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "late"}})])
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    ctx = make_context()
    monkeypatch.setattr(analyze_lro_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    try:
        result = _poll_or_failure(t, OP, "s1", token_id=None, ctx=ctx, retry_after=None, limit=_live_limit(lambda: clock[0]))
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)

    assert isinstance(result, TransformResult)
    assert result.reason["reason"] == "poll_timeout"
    assert fake.get_calls == 1


@pytest.mark.parametrize(("retry_after", "expected_wait"), [(None, 1.0), (3.0, 3.0), (20.0, 20.0)])
def test_first_poll_waits_for_interval_or_retry_after(
    monkeypatch: pytest.MonkeyPatch, retry_after: float | None, expected_wait: float
) -> None:
    t = _t_for_lro(poll_interval_seconds=1.0, poll_timeout_seconds=30.0)
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "ok"}})])
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    clock = [0.0]
    waits: list[float] = []

    def wait(timeout: float) -> bool:
        waits.append(timeout)
        clock[0] += timeout
        return False

    monkeypatch.setattr(analyze_lro_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(t._shutdown, "wait", wait)
    try:
        result = _poll_or_failure(
            t, OP, "s1", token_id=None, ctx=make_context(), retry_after=retry_after, limit=_live_limit(lambda: clock[0])
        )
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)

    assert isinstance(result, analyze_lro_module.AnalyzeProjection)
    assert result.fields == {"di_content": "ok"}
    assert waits == [expected_wait]
    assert fake.get_calls == 1


def test_malformed_unknown_status() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(200, body={"status": "weird"})]))
    assert result.reason["reason"] == "malformed_response"
    assert result.reason["error_type"] == "unknown_status"


def test_malformed_missing_analyze_result() -> None:
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded"})]))
    assert result.reason["reason"] == "malformed_response"
    assert result.reason["error_type"] == "missing_analyze_result"


def test_malformed_invalid_json() -> None:
    t = _t_for_lro()

    invalid = httpx.Response(200, text="{not json", request=httpx.Request("GET", OP))
    result = _run_with_fake(t, _FakeClient(_post_202(), [invalid]))
    assert result.reason["reason"] == "malformed_response"
    assert result.reason["error_type"] == "invalid_json"


def test_facet_wrong_type_is_malformed() -> None:
    t = _t_for_lro(extract={"tables": "di_tables"})
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x", "tables": {"not": "list"}}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.reason["reason"] == "malformed_response"


def test_malformed_pages_with_content_only_config_fails_closed() -> None:
    """Regression: a malformed `pages` (present-but-not-a-list) must fail the row closed even
    when neither page_count_field nor a pages facet is configured. Previously the unguarded
    success-metadata count_pages() raised past the executor and crashed the whole batch."""
    t = _t_for_lro()  # default BASE config: content_field only, no page_count_field, no pages facet
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x", "pages": "not-a-list"}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.status == "error"
    assert result.reason["reason"] == "malformed_response"


def test_success_reason_includes_warning_count() -> None:
    t = _t_for_lro()
    done = _Resp(
        200,
        body={"status": "succeeded", "analyzeResult": {"content": "x", "warnings": [{"code": "w1"}, {"code": "w2"}]}},
    )
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.status == "success"
    assert result.success_reason["metadata"]["warning_count"] == 2


def test_analysis_failed_error_code_is_length_capped() -> None:
    t = _t_for_lro()
    long_code = "X" * 500
    failed = _Resp(200, body={"status": "failed", "error": {"code": long_code, "message": "leak"}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [failed]))
    assert result.reason["reason"] == "analysis_failed"
    assert len(result.reason["cause"]) == 128


def test_declared_input_fields_includes_source_field() -> None:
    t = _transform(source_field="my_doc_ref")
    assert "my_doc_ref" in t.declared_input_fields


# ── Capacity retry (R14) ───────────────────────────────────────────────────


def test_capacity_retry_then_success() -> None:
    t = _t_for_lro()
    # submit returns 429 then 202; poll succeeds. Capacity retry recovers.
    fake = _FakeClient([_Resp(429), _post_202()], [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "ok"}})])
    result = _run_with_fake(t, fake)
    assert result.status == "success"
    assert result.row.to_dict()["di_content"] == "ok"


def test_retry_timeout_on_exhausted_budget() -> None:
    t = _t_for_lro()
    t._max_capacity_retry_seconds = -1  # deadline already passed → first 429 yields retry_timeout
    result = _run_with_fake(t, _FakeClient(_Resp(429), []))
    assert result.reason["reason"] == "retry_timeout"
    assert result.reason["status_code"] == 429


# ── Shutdown + body-too-large (R1) ─────────────────────────────────────────


def test_shutdown_requested() -> None:
    t = _t_for_lro()
    t._shutdown.set()
    result = _run_with_fake(t, _FakeClient(_post_202(), []))
    assert result.reason["reason"] == "shutdown_requested"


def test_body_too_large_is_per_row_not_batch_cancel() -> None:
    t = _t_for_lro()
    payload = HTTPCallResponse(status_code=200, headers={}, body_size=999, body={"_truncated": True})

    class _BodyTooLargeClient(_FakeClient):
        def get(self, url: str, *, response_classifier: ResponseClassifier, timeout: float | None = None) -> Any:
            del url, timeout, response_classifier
            self.get_calls += 1
            raise HTTPResponseBodyRefused(
                reason=ResponseRefusedReason.SIZE_LIMIT, body_size=999, max_body_bytes=10, response_payload=payload
            )

    result = _run_with_fake(t, _BodyTooLargeClient(_post_202(), []))
    assert result.reason["reason"] == "body_too_large"
    assert result.reason["body_size"] == 999
    assert result.reason["max_body_bytes"] == 10


# ── Worker dispatch + lifecycle (R11) ──────────────────────────────────────


def test_process_row_cleans_up_client() -> None:
    t = _t_for_lro()
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x"}})])
    with t._http_clients_lock:
        t._http_clients["state-9"] = fake
    ctx = Mock(spec_set=["state_id", "token", "call_mode_session"])
    ctx.state_id = "state-9"
    ctx.call_mode_session = None
    ctx.token = None
    result = t._process_row(_row(), ctx)
    assert result.status == "success"
    assert fake.closed  # finally-block popped + closed the client
    assert "state-9" not in t._http_clients


def test_close_is_idempotent_without_batch_init() -> None:
    t = _t_for_lro()
    t.close()
    t.close()  # second close must not raise
    assert t._shutdown.is_set()


# ── Real AuditedHTTPClient streaming path via respx (R12) ──────────────────


@respx.mock
def test_real_client_streaming_lro_sends_apikey_and_overload() -> None:
    """Drives the REAL AuditedHTTPClient (streaming, because max_response_body_bytes is set)
    through respx: verifies the 202 + Operation-Location header survive streaming reconstruction,
    the poll GET completes, and the real POST carried the api-key header and _overload param."""
    t = _t_for_lro(extract={"tables": "di_tables"})
    recorder = Mock(spec=ExecutionRepository)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.record_call = Mock(spec_set=lambda *args, **kwargs: None)
    t._recorder = recorder
    t._run_id = "run-1"
    events: list[object] = []
    t._telemetry_emit = events.append
    t._poll_interval_seconds = 0.0
    t._poll_max_interval_seconds = 0.0

    respx.post(url__regex=r".*/documentModels/prebuilt-layout:analyze.*").mock(
        return_value=httpx.Response(202, headers={"operation-location": OP})
    )
    respx.get(OP).mock(
        return_value=httpx.Response(200, json={"status": "succeeded", "analyzeResult": {"content": "# Real", "tables": [{"rowCount": 1}]}})
    )

    result = t._process_single_with_state(_row(), "s-real", ctx=make_context(run_id="run-1"), token_id=None)
    try:
        assert result.status == "success"
        out = result.row.to_dict()
        assert out["di_content"] == "# Real"
        assert out["di_tables"] == [{"rowCount": 1}]

        post_request = respx.calls[0].request
        assert post_request.method == "POST"
        assert post_request.headers["Ocp-Apim-Subscription-Key"] == "k"
        assert "_overload=analyzeDocument" in str(post_request.url)
        assert "api-version=2024-11-30" in str(post_request.url)
        assert respx.calls[-1].request.method == "GET"
        http_events = [event for event in events if isinstance(event, ExternalCallCompleted) and event.call_type == CallType.HTTP]
        assert http_events
    finally:
        with t._http_clients_lock:
            client = t._http_clients.pop("s-real", None)
        if client is not None:
            client.close()


# ── Audit projection: SAS credentials are fingerprinted, never stored raw ──


@pytest.mark.parametrize(
    ("submit_status", "location", "poll_bodies", "reason", "row_status"),
    [
        pytest.param(200, OP, [], "lro.submit_status", "error", id="submit-status"),
        pytest.param(202, None, [], "lro.operation_location_missing", "error", id="submit-location"),
        pytest.param(202, "https://other.example/jobs/1", [], "lro.operation_location_untrusted", "error", id="untrusted-location"),
        pytest.param(202, OP, [{}], "lro.poll_status", "error", id="poll-envelope"),
        pytest.param(202, OP, [{"status": "succeeded", "analyzeResult": {"content": 5}}], "lro.invalid_result", "error", id="poll-result"),
        pytest.param(202, OP, [{"status": "failed"}], "job.failed", "error", id="provider-failed"),
        pytest.param(202, OP, [{"status": "skipped"}], "job.failed", "error", id="provider-skipped"),
        pytest.param(202, OP, [{"status": "failed", "error": {"code": "BadInput"}}], "job.failed", "error", id="provider-code"),
        pytest.param(
            202,
            OP,
            [{"status": "running"}, {"status": "succeeded", "analyzeResult": {"content": "ok"}}],
            None,
            "success",
            id="running-then-succeeded",
        ),
    ],
)
@respx.mock
def test_document_intelligence_classifies_each_lro_response(submit_status, location, poll_bodies, reason, row_status) -> None:
    transform = _t_for_lro()
    from tests.unit.plugins.clients.test_http import recorded_row

    transform._telemetry_emit = lambda _event: None
    transform._poll_interval_seconds = 0.0
    transform._poll_max_interval_seconds = 0.0
    respx.post(url__regex=r".*/documentModels/prebuilt-layout:analyze.*").respond(
        submit_status, headers={} if location is None else {"operation-location": location}
    )
    if poll_bodies:
        respx.get(OP).mock(side_effect=[httpx.Response(200, json=body) for body in poll_bodies])

    with recorded_row() as (ctx, factory):
        transform._recorder = ctx.landscape
        transform._run_id = ctx.run_id
        try:
            result = transform._process_single_with_state(_row(), "state-1", ctx=ctx, token_id="tok-1")
        finally:
            for client in transform._http_clients.values():
                client.close()
        calls = sorted(factory.execution.get_all_calls_for_run(ctx.run_id), key=lambda call: call.call_index)
    assert result.status == row_status
    assert len(calls) == 1 + len(poll_bodies)
    assert all(call.status is CallStatus.SUCCESS and call.error_json is None for call in calls[:-1])
    final = calls[-1]
    assert final.status is (CallStatus.SUCCESS if reason is None else CallStatus.ERROR)
    if reason is not None:
        assert final.error_json is not None
        error = json.loads(final.error_json)
        assert error["reason"] == reason
        assert error["status_code"] == (200 if poll_bodies else submit_status)
        if reason.startswith("job."):
            assert error["type"] == "ServiceReportedFailureError"
            expected_cause = (
                "BadInput" if "error" in poll_bodies[-1] else ("skipped" if poll_bodies[-1]["status"] == "skipped" else "unknown")
            )
            assert error["cause"] == expected_cause
            assert result.reason == {"reason": "analysis_failed", "error_type": "failed", "cause": expected_cause}


_SAS_URL = "https://acct.blob.core.windows.net/docs/a.pdf?sv=2024-11-04&sp=r&sig=SECRETSIGVALUE%3D"


def test_url_submit_sends_sas_verbatim_but_audits_it_fingerprinted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "unit-test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    t = _t_for_lro()
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x"}})])

    result = _run_with_fake(t, fake, row=_row(url=_SAS_URL))

    assert result.status == "success"
    [(wire, audit)] = fake.posts
    assert wire == {"urlSource": _SAS_URL}
    assert set(audit) == {"urlSource"}
    assert "SECRETSIGVALUE" not in audit["urlSource"]
    assert "sig=%3Cfingerprint%3A" in audit["urlSource"]
    assert "sv=2024-11-04" in audit["urlSource"]  # non-credential parameters stay readable


def test_missing_fingerprint_key_refuses_the_document_before_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    fake = _FakeClient(_post_202(), [])
    result = _run_with_fake(_t_for_lro(), fake, row=_row(url=_SAS_URL))
    assert result.status == "error" and not result.retryable
    assert "Set ELSPETH_FINGERPRINT_KEY" in result.reason["error"]
    assert "SECRETSIGVALUE" not in repr(result.reason) and "blob.core" not in repr(result.reason)
    assert not fake.posts


def test_url_without_credentials_is_audited_unchanged() -> None:
    t = _t_for_lro()
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x"}})])
    _run_with_fake(t, fake)
    assert fake.posts == [({"urlSource": "https://x/y.pdf"}, {"urlSource": "https://x/y.pdf"})]


@respx.mock
def test_real_client_records_fingerprinted_sas_and_sends_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through AuditedHTTPClient: the wire carries the SAS, the Landscape record does not."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "unit-test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    t = _t_for_lro()
    recorder = Mock(spec=ExecutionRepository)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.record_call = Mock(spec_set=lambda *args, **kwargs: None)
    t._recorder = recorder
    t._run_id = "run-1"
    t._telemetry_emit = lambda event: None
    t._poll_interval_seconds = 0.0
    t._poll_max_interval_seconds = 0.0
    respx.post(url__regex=r".*/documentModels/prebuilt-layout:analyze.*").mock(
        return_value=httpx.Response(202, headers={"operation-location": OP})
    )
    respx.get(OP).mock(return_value=httpx.Response(200, json={"status": "succeeded", "analyzeResult": {"content": "x"}}))

    result = t._process_single_with_state(_row(url=_SAS_URL), "s-sas", ctx=make_context(run_id="run-1"), token_id=None)
    try:
        assert result.status == "success"
        assert json.loads(respx.calls[0].request.content) == {"urlSource": _SAS_URL}
        recorded = repr(recorder.record_call.call_args_list)
        assert recorder.begin_call.call_count == recorder.record_call.call_count
        assert recorder.record_call.call_args_list
        assert "SECRETSIGVALUE" not in recorded
        assert "sv=2024-11-04" in recorded  # positive control: the request URL is in the record
        assert "sig=%3Cfingerprint%3A" in recorded
    finally:
        with t._http_clients_lock:
            client = t._http_clients.pop("s-sas", None)
        if client is not None:
            client.close()


# ── Terminal statuses ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "status", "cause"),
    [
        ({"status": "canceled"}, "canceled", "canceled"),
        ({"status": "canceled", "error": {"code": "OperationCanceled"}}, "canceled", "OperationCanceled"),
        ({"status": "skipped"}, "failed", "skipped"),
        ({"status": "failed", "error": {"code": "InvalidContent"}}, "failed", "InvalidContent"),
        ({"status": "failed"}, "failed", "unknown"),
    ],
)
def test_terminal_non_success_statuses_are_analysis_failed(body: dict[str, Any], status: str, cause: str) -> None:
    """``canceled``/``skipped`` are documented 2024-11-30 statuses, not malformed responses."""
    t = _t_for_lro()
    result = _run_with_fake(t, _FakeClient(_post_202(), [_Resp(200, body=body)]))
    assert result.reason == {"reason": "analysis_failed", "error_type": status, "cause": cause}


# ── Bounded Azure error codes on rejected calls ────────────────────────────


def test_submit_rejection_carries_bounded_azure_codes_not_message() -> None:
    t = _t_for_lro()
    body = {"error": {"code": "InvalidRequest", "message": "secret detail", "innererror": {"code": "InvalidContentSourceFormat"}}}
    result = _run_with_fake(t, _FakeClient(_Resp(400, body=body), []))
    assert result.reason == {
        "reason": "api_error",
        "error_type": "submit_rejected",
        "status_code": 400,
        "code": "InvalidRequest",
        "cause": "InvalidContentSourceFormat",
    }
    assert "secret detail" not in json.dumps(result.reason)


def test_submit_rejection_without_a_parseable_envelope_has_no_cause() -> None:
    t = _t_for_lro()
    resp = httpx.Response(401, text="<html>denied</html>", request=httpx.Request("POST", _ENDPOINT))
    result = _run_with_fake(t, _FakeClient(resp, []))
    assert result.reason == {"reason": "api_error", "error_type": "submit_rejected", "status_code": 401}


# ── Retry-After is honoured, never past the budget ─────────────────────────


def _clocked(monkeypatch: pytest.MonkeyPatch, t: AzureDocumentIntelligence) -> list[float]:
    clock = [0.0]
    waits: list[float] = []

    def wait(timeout: float) -> bool:
        waits.append(timeout)
        clock[0] += timeout
        return False

    monkeypatch.setattr(analyze_lro_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(t._shutdown, "wait", wait)
    return waits


def test_capacity_retry_honours_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    t = _t_for_lro(poll_interval_seconds=1.0)
    waits = _clocked(monkeypatch, t)
    fake = _FakeClient(
        [_Resp(429, headers={"retry-after": "7"}), _post_202()],
        [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "ok"}})],
    )
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        result = t._process_single_with_state(_row(), "s1", ctx=make_context(), token_id=None)
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)
    assert result.status == "success"
    assert waits[0] == 7.0  # not the 0.05s backoff floor


def test_capacity_retry_after_beyond_the_budget_fails_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    t = _t_for_lro(max_capacity_retry_seconds=5)
    waits = _clocked(monkeypatch, t)
    fake = _FakeClient([_Resp(503, headers={"retry-after": "3600"})], [])
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        result = t._process_single_with_state(_row(), "s1", ctx=make_context(), token_id=None)
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)
    assert waits == []  # sleeping the budget away could not change the outcome
    assert result.reason["reason"] == "retry_timeout"
    assert result.reason["status_code"] == 503


def test_running_poll_retry_after_lengthens_the_next_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    t = _t_for_lro(poll_interval_seconds=1.0, poll_max_interval_seconds=2.0)
    waits = _clocked(monkeypatch, t)
    fake = _FakeClient(
        _post_202(),
        [
            _Resp(200, headers={"retry-after": "9"}, body={"status": "running"}),
            _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "ok"}}),
        ],
    )
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        result = t._process_single_with_state(_row(), "s1", ctx=make_context(), token_id=None)
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)
    assert result.status == "success"
    assert waits == [1.0, 9.0]


@pytest.mark.parametrize(
    ("value", "expected"), [("2", 2.0), ("0", 0.0), ("-1", None), ("nan", None), ("inf", None), ("soon", None), (None, None)]
)
def test_parse_retry_after(value: str | None, expected: float | None) -> None:
    assert AzureDocumentIntelligence._parse_retry_after(value) == expected


# ── Batch wait budget covers a full in-flight request ─────────────────────


def test_batch_wait_budget_covers_the_last_request_timeout() -> None:
    t = _transform(poll_timeout_seconds=10, max_capacity_retry_seconds=10, request_timeout_seconds=600, batch_wait_timeout_seconds=1)
    assert t._effective_batch_wait_timeout_seconds == 10 + 10 + 600 + 30


# ── base64 is validated locally, before a billed and audited submit ───────


@pytest.mark.parametrize(
    "value",
    ["data:application/pdf;base64,JVBERi0=", "JVBE Ri0=", "JVBERi0", "JVBERi0-_w==", "===="],
)
def test_invalid_base64_is_rejected_without_a_submit(value: str) -> None:
    t = _t_for_lro(source_mode="base64", source_field="doc_b64")
    fake = _FakeClient([], [])
    result = _run_with_fake(t, fake, row=_row(url=value, field="doc_b64"))
    assert result.reason == {"reason": "invalid_input", "field": "doc_b64", "error_type": "invalid_base64"}
    assert fake.posts == []


def test_valid_base64_is_submitted_and_audited_as_is() -> None:
    t = _t_for_lro(source_mode="base64", source_field="doc_b64")
    fake = _FakeClient(_post_202(), [_Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "x"}})])
    result = _run_with_fake(t, fake, row=_row(url="JVBERi0xLjQK", field="doc_b64"))
    assert result.status == "success"
    assert fake.posts == [({"base64Source": "JVBERi0xLjQK"}, {"base64Source": "JVBERi0xLjQK"})]


# ── fields_field and metadata_field ────────────────────────────────────────


def test_fields_and_metadata_outputs() -> None:
    t = _t_for_lro(fields_field="di_fields", metadata_field="di_meta")
    done = _Resp(
        200,
        body={
            "status": "succeeded",
            "analyzeResult": {
                "modelId": "prebuilt-invoice",
                "content": "x",
                "pages": [{}],
                "warnings": [{"code": "ModelDeprecated", "message": "ignore me"}],
                "documents": [{"fields": {"InvoiceTotal": {"type": "currency", "valueCurrency": {"amount": 5.0}}}}],
            },
        },
    )
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.status == "success"
    out = result.row.to_dict()
    assert out["di_fields"] == {"InvoiceTotal": {"amount": 5.0}}
    assert out["di_meta"] == {
        "model_id": "prebuilt-invoice",
        "api_version": "2024-11-30",
        "operation_id": "abc",
        "page_count": 1,
        "document_count": 1,
        "warning_count": 1,
        "warning_codes": ["ModelDeprecated"],
        "content_format": "text",
        "features": [],
        "result_status": "succeeded",
    }
    declared = {name: contract.python_type for name, contract in t._stamped_output_field_contracts().items()}
    assert declared["di_fields"] is object
    assert declared["di_meta"] is object
    verify_produced_output_types(transform=t, input_row=_row(), emitted_rows=[result.row])


def test_fields_field_alone_is_a_valid_output_target() -> None:
    data = {key: value for key, value in BASE.items() if key != "content_field"}
    cfg = AzureDocumentIntelligenceConfig.from_dict({**data, "fields_field": "f"}, plugin_name="azure_document_intelligence")
    assert cfg.all_output_field_names() == ["f"]


def test_malformed_document_fields_fail_the_row_closed() -> None:
    t = _t_for_lro(fields_field="di_fields")
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"documents": [{"fields": {"A": {"no": "type"}}}]}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.status == "error"
    assert result.reason["reason"] == "malformed_response"


def test_reported_model_id_that_is_not_a_model_id_is_not_echoed() -> None:
    t = _t_for_lro()
    done = _Resp(200, body={"status": "succeeded", "analyzeResult": {"modelId": "<script>" * 40, "content": "x"}})
    result = _run_with_fake(t, _FakeClient(_post_202(), [done]))
    assert result.success_reason["metadata"]["model_id"] == "prebuilt-layout"


def test_new_output_options_are_output_naming_keys() -> None:
    assert {"fields_field", "metadata_field"} <= AzureDocumentIntelligence.output_naming_config_keys


# ── Review follow-ups: row values and responses that used to end the run ───


@pytest.mark.parametrize("url", ["http://[::1", "https://[bad]/x.pdf", "https://a]b/x"])
def test_url_with_a_malformed_authority_fails_the_row_not_the_run(url: str) -> None:
    """urlparse raises ValueError on these; the row must fail closed without a submit."""
    t = _t_for_lro()
    fake = _FakeClient([], [])
    result = _run_with_fake(t, fake, row=_row(url=url))
    assert result.reason == {"reason": "invalid_input", "field": "doc_url", "error_type": "invalid_document_url"}
    assert fake.posts == []


@pytest.mark.parametrize(
    ("reason", "category"),
    [
        (ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED, "api_error"),
        (MalformedResponseReason.CONTENT_CODING_INVALID, "malformed_response"),
    ],
)
def test_refused_response_encoding_is_per_row_not_batch_cancel(
    reason: ResponseRefusedReason | MalformedResponseReason, category: str
) -> None:
    t = _t_for_lro()
    payload = HTTPCallResponse(status_code=200, headers={}, body_size=0, body={"_truncated": True})

    class _EncodingRefusedClient(_FakeClient):
        def get(self, url: str, *, response_classifier: ResponseClassifier, timeout: float | None = None) -> Any:
            del url, timeout, response_classifier
            raise HTTPResponseBodyRefused(reason=reason, response_payload=payload)

    result = _run_with_fake(t, _EncodingRefusedClient(_post_202(), []))
    assert result.reason == {"reason": category, "error_type": reason.value, "error": reason.value}
    assert not result.retryable


def _run_clocked(t: AzureDocumentIntelligence, fake: _FakeClient) -> Any:
    with t._http_clients_lock:
        t._http_clients["s1"] = fake
    try:
        return t._process_single_with_state(_row(), "s1", ctx=make_context(), token_id=None)
    finally:
        with t._http_clients_lock:
            t._http_clients.pop("s1", None)


def test_late_poll_capacity_response_still_gets_its_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 on a poll long after the row started must retry, not fail with zero attempts."""
    t = _t_for_lro(
        poll_interval_seconds=400.0, poll_max_interval_seconds=400.0, poll_timeout_seconds=1800.0, max_capacity_retry_seconds=300
    )
    _clocked(monkeypatch, t)
    fake = _FakeClient(
        _post_202(),
        [_Resp(429), _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "late but fine"}})],
    )
    result = _run_clocked(t, fake)
    # The first poll happens at t=400s, past the old row-wide 300s capacity anchor.
    assert result.status == "success"
    assert fake.get_calls == 2


def test_oversized_poll_retry_after_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    t = _t_for_lro(poll_interval_seconds=1.0, poll_timeout_seconds=3600.0)
    waits = _clocked(monkeypatch, t)
    fake = _FakeClient(
        _Resp(202, headers={"operation-location": OP, "retry-after": "100000"}),
        [
            _Resp(200, headers={"retry-after": "100000"}, body={"status": "running"}),
            _Resp(200, body={"status": "succeeded", "analyzeResult": {"content": "ok"}}),
        ],
    )
    result = _run_clocked(t, fake)
    assert result.status == "success"
    assert waits == [60.0, 60.0]


def test_large_base64_is_validated_in_one_pass() -> None:
    assert AzureDocumentIntelligence._is_valid_base64("QUJD" * 500_000)
    assert not AzureDocumentIntelligence._is_valid_base64("QUJD" * 500_000 + "!")
