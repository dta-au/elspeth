"""azure_ai_search_index sink: config, member partition, commit and reconcile.

The Azure boundary is faked at HTTP: a stateful ``httpx.MockTransport`` index
answers the two endpoints the client calls, so the real client's request
building and Tier-3 response parsing run in every test. No network is used.
"""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json as contract_canonical_json
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import (
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectExecutionPurpose,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest
from elspeth.plugins.infrastructure.clients import azure_search_index as client_module
from elspeth.plugins.infrastructure.clients.azure_search_index import AzureSearchIndexClient, AzureSearchIndexClientError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks.azure_ai_search_index_sink import AzureAISearchIndexSink
from tests.fixtures.base_classes import inject_write_failure

_HOST = "catalogue-reference.search.windows.net"
_PINNED_IP = "203.0.113.10"
_SENTINEL = "SNTL_AZIDX_VALUE_5521"


def _config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "endpoint": f"https://{_HOST}",
        "index": "approved-documents",
        "api_key": "test-admin-key",
        "field_title": "title",
        "field_mapping": {"id_field": "doc_id", "content_field": "body", "title_field": "heading", "metadata_fields": ["category"]},
        "schema": {"mode": "observed"},
    }
    config.update(overrides)
    return config


class FakeIndex:
    """One Azure AI Search index behind the two document endpoints the sink uses."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, object]] = {}
        self.requests: list[httpx.Request] = []
        # Per-key overrides of the per-document verdict: (status, statusCode).
        self.document_verdicts: dict[str, tuple[bool, int]] = {}
        self.index_response: Callable[[httpx.Request], httpx.Response] | None = None
        self.lookup_response: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/indexes/approved-documents/docs/index":
            if self.index_response is not None:
                return self.index_response(request)
            item = json.loads(request.content)["value"][0]
            key = item["id"]
            succeeded, code = self.document_verdicts[key] if key in self.document_verdicts else (True, 201)
            if succeeded:
                self.documents[key] = {name: value for name, value in item.items() if name != "@search.action"}
            body = {"value": [{"key": key, "status": succeeded, "errorMessage": None if succeeded else "rejected", "statusCode": code}]}
            return httpx.Response(200 if succeeded else 207, json=body)
        if request.method == "GET" and path.startswith("/indexes/approved-documents/docs/"):
            if self.lookup_response is not None:
                return self.lookup_response(request)
            key = path.rsplit("/", 1)[1]
            if key not in self.documents:
                return httpx.Response(404, json={"error": {"code": "", "message": "not found"}})
            select = urllib.parse.parse_qs(request.url.query.decode())["$select"][0].split(",")
            stored = self.documents[key]
            return httpx.Response(200, json={name: stored[name] for name in select if name in stored})
        return httpx.Response(400, json={"error": {"message": "unexpected route"}})


@pytest.fixture(autouse=True)
def _pinned_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request is pinned to a TEST-NET address without live DNS."""

    def pinned(url: str, timeout: float = 5.0, **_: object) -> SSRFSafeRequest:
        del timeout
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        assert parsed.hostname == _HOST
        return SSRFSafeRequest(
            original_url=url,
            resolved_ip=_PINNED_IP,
            host_header=_HOST,
            port=443,
            path=path,
            scheme="https",
            bare_hostname=_HOST,
        )

    monkeypatch.setattr(client_module, "validate_url_for_ssrf", pinned)


def _wire(sink: AzureAISearchIndexSink, index: FakeIndex) -> AzureAISearchIndexSink:
    client = AzureSearchIndexClient(
        endpoint=f"https://{_HOST}",
        index="approved-documents",
        api_version="2024-07-01",
        api_key="test-admin-key",
        use_managed_identity=False,
        client_id=None,
        request_timeout=5.0,
        limiter=None,
    )
    client._http = httpx.Client(transport=httpx.MockTransport(index))
    sink._client = client
    return sink


def _sink(index: FakeIndex | None = None, **overrides: Any) -> AzureAISearchIndexSink:
    sink = inject_write_failure(AzureAISearchIndexSink(_config(**overrides)))
    return _wire(sink, index) if index is not None else sink


def _member(ordinal: int, row: dict[str, object]) -> SinkEffectMember:
    lineage_json = "[]"
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{ordinal}",
        row_id=f"row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json=lineage_json,
        lineage_hash=hashlib.sha256(lineage_json.encode()).hexdigest(),
        payload_hash=hashlib.sha256(contract_canonical_json(row).encode()).hexdigest(),
        row=row,
        member_effect_id=stable_hash({"effect": "a" * 64, "ordinal": ordinal}),
    )


def _ctx() -> RestrictedSinkEffectContext:
    return RestrictedSinkEffectContext(
        run_id="run-1",
        run_started_at=datetime(2026, 11, 29, tzinfo=UTC),
        operation_id="operation-1",
        sink_node_id="sink-1",
    )


def _prepare(
    sink: AzureAISearchIndexSink, rows: list[dict[str, object]]
) -> tuple[SinkEffectPlan, tuple[SinkEffectMember, ...], SinkEffectPipelineMembersInput]:
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    effect_input = SinkEffectPipelineMembersInput(members, members, len(members))
    ctx = _ctx()
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), ctx)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), ctx)
    return plan, members, effect_input


def _row(doc_id: str = "doc-1", body: str = "Refunds take ten days.", **extra: object) -> dict[str, object]:
    return {"doc_id": doc_id, "body": body, "heading": "Refunds", "category": "billing", **extra}


class TestConfig:
    def test_minimal_config_declares_key_and_content_as_required(self) -> None:
        sink = _sink()
        assert {"doc_id", "body"} <= sink.declared_required_fields
        assert {"heading", "category"} <= sink.config_named_input_columns()

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            pytest.param({"api_key": None}, "api_key or use_managed_identity", id="no-auth"),
            pytest.param({"use_managed_identity": True}, "only one of api_key", id="both-auth"),
            pytest.param({"endpoint": f"http://{_HOST}"}, "HTTPS", id="http-endpoint"),
            pytest.param({"field_title": None}, "field_title and field_mapping.title_field", id="title-unpaired"),
            pytest.param({"field_id": "bad-name"}, "field name", id="bad-index-field"),
            pytest.param(
                {"field_mapping": {"id_field": "doc_id", "content_field": "body", "metadata_fields": ["has-dash"]}, "field_title": None},
                "Azure AI Search field name",
                id="metadata-field-name",
            ),
            pytest.param(
                {"field_mapping": {"id_field": "doc_id", "content_field": "body", "metadata_fields": ["content"]}, "field_title": None},
                "must be distinct",
                id="metadata-collides-with-content",
            ),
        ],
    )
    def test_invalid_config_is_refused(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(PluginConfigError, match=message):
            AzureAISearchIndexSink(_config(**overrides))

    def test_fixed_schema_refuses_unknown_and_mistyped_mapped_fields(self) -> None:
        fixed = {"mode": "fixed", "fields": ["doc_id: str", "body: str", "heading: str", "category: str"]}
        AzureAISearchIndexSink(_config(schema=fixed))
        with pytest.raises(PluginConfigError, match="not in the schema"):
            AzureAISearchIndexSink(_config(schema={"mode": "fixed", "fields": ["doc_id: str", "body: str", "heading: str"]}))
        with pytest.raises(PluginConfigError, match="of type 'int'"):
            AzureAISearchIndexSink(
                _config(schema={"mode": "fixed", "fields": ["doc_id: int", "body: str", "heading: str", "category: str"]})
            )
        vector_typed_str = {"mode": "fixed", "fields": ["doc_id: str", "body: str", "heading: str", "category: str", "embedding: str"]}
        mapping = {
            "id_field": "doc_id",
            "content_field": "body",
            "title_field": "heading",
            "vector_field": "embedding",
            "metadata_fields": ["category"],
        }
        with pytest.raises(PluginConfigError, match="of type 'str'"):
            AzureAISearchIndexSink(_config(schema=vector_typed_str, field_vector="contentVector", field_mapping=mapping))

    def test_effect_mode_resolves_to_overwrite_except_for_audit_export(self) -> None:
        assert AzureAISearchIndexSink._resolve_sink_effect_mode({}, purpose=SinkEffectExecutionPurpose.FRESH) == ResolvedSinkEffectMode(
            "overwrite"
        )
        assert AzureAISearchIndexSink._resolve_sink_effect_mode({}, purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT) is None


class TestPrepare:
    def test_invalid_members_divert_individually_with_value_free_reasons(self) -> None:
        sink = _sink()
        rows: list[dict[str, object]] = [
            _row("doc-1"),
            _row(f"has space {_SENTINEL}"),
            _row("doc-3", body=""),
            _row("doc-1", body=f"duplicate {_SENTINEL}"),
            _row("doc-5", category={"nested": _SENTINEL}),
            {"doc_id": "doc-6", "heading": "no body"},
            _row("doc-7", heading=7),
        ]
        plan, _members, _effect_input = _prepare(sink, rows)
        evidence = deep_thaw(plan.safe_evidence)
        assert evidence["accepted_ordinals"] == [0]
        assert evidence["diverted_ordinals"] == [1, 2, 3, 4, 5, 6]
        assert plan.descriptor_mode is SinkEffectDescriptorMode.PRECOMPUTED
        assert _SENTINEL not in json.dumps(evidence)

    def test_a_group_with_no_publishable_member_is_a_no_publication_effect(self) -> None:
        plan, _members, _effect_input = _prepare(_sink(), [_row("bad key")])
        assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
        assert deep_thaw(plan.safe_evidence)["publication_kind"] == "virtual"

    def test_vector_rows_are_validated(self) -> None:
        mapping = {
            "id_field": "doc_id",
            "content_field": "body",
            "title_field": "heading",
            "vector_field": "embedding",
            "metadata_fields": ["category"],
        }
        sink = _sink(field_vector="contentVector", field_mapping=mapping)
        rows: list[dict[str, object]] = [
            _row("doc-1", embedding=[0.1, 0.2, 3]),
            _row("doc-2", embedding=[]),
            _row("doc-3", embedding=[0.1, True]),
            _row("doc-4", embedding="0.1,0.2"),
            _row("doc-5"),
        ]
        plan, _members, _effect_input = _prepare(sink, rows)
        assert deep_thaw(plan.safe_evidence)["accepted_ordinals"] == [0]

    def test_plan_is_deterministic_over_the_same_input(self) -> None:
        rows = [_row("doc-1"), _row("doc-2")]
        first, _, _ = _prepare(_sink(), rows)
        second, _, _ = _prepare(_sink(), rows)
        assert first.plan_hash == second.plan_hash
        assert first.payload_hash == second.payload_hash


class TestCommit:
    def test_commit_uploads_the_mapped_document_through_the_pinned_host(self) -> None:
        index = FakeIndex()
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1")])

        result = sink.commit_member_effect(plan, members[0], effect_input, _ctx())

        assert result.diverted_ordinals == ()
        assert index.documents["doc-1"] == {
            "id": "doc-1",
            "content": "Refunds take ten days.",
            "title": "Refunds",
            "category": "billing",
        }
        request = index.requests[0]
        assert request.url.host == _PINNED_IP
        assert request.headers["Host"] == _HOST
        assert request.headers["api-key"] == "test-admin-key"
        assert request.extensions["sni_hostname"] == _HOST.encode("ascii")
        assert json.loads(request.content)["value"][0]["@search.action"] == "upload"

    def test_vector_is_sent_as_a_json_list(self) -> None:
        index = FakeIndex()
        mapping = {
            "id_field": "doc_id",
            "content_field": "body",
            "title_field": "heading",
            "vector_field": "embedding",
            "metadata_fields": ["category"],
        }
        sink = _sink(index, field_vector="contentVector", field_mapping=mapping)
        plan, members, effect_input = _prepare(sink, [_row("doc-1", embedding=[0.5, 1])])
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        assert index.documents["doc-1"]["contentVector"] == [0.5, 1.0]

    def test_a_per_document_400_diverts_only_that_member(self) -> None:
        index = FakeIndex()
        index.document_verdicts["doc-2"] = (False, 400)
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1"), _row("doc-2")])
        result = sink.commit_member_effect(plan, members[1], effect_input, _ctx())
        assert result.diverted_ordinals == (1,)
        assert result.accepted_ordinals == (0,)
        assert deep_thaw(result.evidence)["classification"] == "diverted"
        assert "rejected" not in json.dumps(deep_thaw(result.evidence))

    @pytest.mark.parametrize("code", [409, 422, 503])
    def test_other_per_document_failures_raise(self, code: int) -> None:
        index = FakeIndex()
        index.document_verdicts["doc-1"] = (False, code)
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1")])
        with pytest.raises(AzureSearchIndexClientError, match=f"per-document status {code}"):
            sink.commit_member_effect(plan, members[0], effect_input, _ctx())

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(httpx.Response(400, json={"error": {"message": "property does not exist"}}), id="request-400"),
            pytest.param(httpx.Response(403, json={"error": {"message": "forbidden"}}), id="request-403"),
            pytest.param(httpx.Response(503, text="busy"), id="request-503"),
            pytest.param(httpx.Response(301, headers={"Location": "https://elsewhere.example/"}), id="redirect"),
            pytest.param(httpx.Response(200, text="not json"), id="invalid-json"),
            pytest.param(httpx.Response(200, json={"value": []}), id="no-result"),
            pytest.param(httpx.Response(200, json={"value": [{"key": "other", "status": True, "statusCode": 200}]}), id="wrong-key"),
            pytest.param(httpx.Response(200, json={"value": [{"key": "doc-1", "status": True, "statusCode": 400}]}), id="status-disagrees"),
            pytest.param(
                httpx.Response(200, json={"value": [{"key": "doc-1", "status": "true", "statusCode": 200}]}), id="mistyped-status"
            ),
        ],
    )
    def test_request_level_and_malformed_responses_raise(self, response: httpx.Response) -> None:
        index = FakeIndex()
        index.index_response = lambda _request: response
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1")])
        with pytest.raises(AzureSearchIndexClientError):
            sink.commit_member_effect(plan, members[0], effect_input, _ctx())

    def test_a_divergent_plan_is_refused_before_io(self) -> None:
        index = FakeIndex()
        sink = _sink(index)
        _plan, members, effect_input = _prepare(sink, [_row("doc-1")])
        other, _, _ = _prepare(sink, [_row("doc-1", body="different text")])
        with pytest.raises(ValueError, match="divergent"):
            sink.commit_member_effect(other, members[0], effect_input, _ctx())
        assert index.requests == []

    def test_ssrf_refusal_raises_without_sending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(url: str, timeout: float = 5.0, **_: object) -> SSRFSafeRequest:
            raise SSRFBlockedError("blocked", kind="blocked_range")

        monkeypatch.setattr(client_module, "validate_url_for_ssrf", refuse)
        index = FakeIndex()
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1")])
        with pytest.raises(AzureSearchIndexClientError, match="SSRF"):
            sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        assert index.requests == []


class TestReconcile:
    def _committed(
        self,
    ) -> tuple[FakeIndex, AzureAISearchIndexSink, SinkEffectPlan, tuple[SinkEffectMember, ...], SinkEffectPipelineMembersInput]:
        index = FakeIndex()
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1"), _row("doc-2")])
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        return index, sink, plan, members, effect_input

    def test_committed_member_reconciles_exact_and_uncommitted_is_not_applied(self) -> None:
        index, _sink_used, plan, members, effect_input = self._committed()
        recovered = _sink(index)
        kinds = [recovered.reconcile_member_effect(plan, member, effect_input, _ctx()).kind for member in members]
        assert kinds == [SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR, SinkEffectReconcileKind.NOT_APPLIED]
        select = urllib.parse.parse_qs(index.requests[-1].url.query.decode())["$select"][0]
        assert select.split(",") == ["id", "content", "title", "category"]

    def test_divergent_document_is_unknown(self) -> None:
        index, sink, plan, members, effect_input = self._committed()
        index.documents["doc-1"]["content"] = "tampered"
        result = sink.reconcile_member_effect(plan, members[0], effect_input, _ctx())
        assert result.kind is SinkEffectReconcileKind.UNKNOWN
        assert deep_thaw(result.evidence)["classification"] == "divergent"

    def test_a_field_missing_from_the_read_back_is_malformed(self) -> None:
        index, sink, plan, members, effect_input = self._committed()
        del index.documents["doc-1"]["category"]
        result = sink.reconcile_member_effect(plan, members[0], effect_input, _ctx())
        assert deep_thaw(result.evidence)["classification"] == "malformed"

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(httpx.Response(500, text="boom"), id="server-error"),
            pytest.param(httpx.Response(400, json={"error": {"message": "field not retrievable"}}), id="not-retrievable"),
            pytest.param(httpx.Response(200, text="[1, 2]"), id="not-an-object"),
        ],
    )
    def test_unreadable_lookup_is_unverifiable(self, response: httpx.Response) -> None:
        index, sink, plan, members, effect_input = self._committed()
        index.lookup_response = lambda _request: response
        result = sink.reconcile_member_effect(plan, members[0], effect_input, _ctx())
        assert result.kind is SinkEffectReconcileKind.UNKNOWN
        assert deep_thaw(result.evidence)["classification"] == "unverifiable"

    def test_numbers_compare_by_value_and_bool_stays_bool(self) -> None:
        index = FakeIndex()
        sink = _sink(index)
        plan, members, effect_input = _prepare(sink, [_row("doc-1", category=3)])
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        index.documents["doc-1"]["category"] = 3.0
        assert (
            sink.reconcile_member_effect(plan, members[0], effect_input, _ctx()).kind
            is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
        )
        index.documents["doc-1"]["category"] = True
        assert sink.reconcile_member_effect(plan, members[0], effect_input, _ctx()).kind is SinkEffectReconcileKind.UNKNOWN


class TestManagedIdentity:
    class _Token:
        def __init__(self, value: object) -> None:
            self.token = value

    class _Credential:
        def __init__(self, value: object) -> None:
            self.value = value
            self.closed = False

        def get_token(self, *scopes: str) -> object:
            assert scopes == ("https://search.azure.com/.default",)
            return TestManagedIdentity._Token(self.value)

        def close(self) -> None:
            self.closed = True

    def _client(self, credential: _Credential) -> AzureSearchIndexClient:
        client = AzureSearchIndexClient(
            endpoint=f"https://{_HOST}",
            index="approved-documents",
            api_version="2024-07-01",
            api_key=None,
            use_managed_identity=True,
            client_id=None,
            request_timeout=5.0,
            limiter=None,
        )
        client._credential = credential
        return client

    def test_bearer_token_is_sent_and_the_credential_is_closed(self) -> None:
        pytest.importorskip("azure.core")
        index = FakeIndex()
        credential = self._Credential("access-value")
        client = self._client(credential)
        client._http = httpx.Client(transport=httpx.MockTransport(index))
        client.lookup_document("doc-1", select=("id",))
        assert index.requests[0].headers["Authorization"] == "Bearer access-value"
        client.close()
        assert credential.closed

    def test_a_non_string_token_is_refused(self) -> None:
        pytest.importorskip("azure.core")
        client = self._client(self._Credential(None))
        with pytest.raises(AzureSearchIndexClientError, match="no usable access token"):
            client.lookup_document("doc-1", select=("id",))
