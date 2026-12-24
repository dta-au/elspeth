"""Completed source requests retain their audit identity even when metadata cannot be replayed."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallStatus, CallType, RunStatus
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.row_data import CallDataState
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
from elspeth.plugins.sources.dataverse import DataverseSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.landscape import make_factory
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink


def _offline_target(url: str) -> SSRFSafeRequest:
    target = httpx.URL(url)
    return SSRFSafeRequest(
        original_url=url,
        resolved_ip="93.184.216.34",
        host_header=target.host,
        port=443,
        path=target.raw_path.decode("ascii"),
        scheme="https",
        bare_hostname=target.host,
    )


def _pipeline(*, fetchxml: bool) -> tuple[PipelineConfig, CollectSink]:
    query = (
        {"fetch_xml": '<fetch><entity name="contact"><attribute name="fullname"/></entity></fetch>'} if fetchxml else {"entity": "contact"}
    )
    source = DataverseSource(
        {
            "environment_url": "https://test.crm.dynamics.com",
            "auth": {"method": "managed_identity"},
            **query,
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }
    )
    source.on_success = "good"
    sink = CollectSink("good")
    return PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(sink)}), sink


@contextmanager
def _offline_pages(annotations: dict[str, object] | str) -> Iterator[list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "EntityDefinitions" in request.url.path:
            return httpx.Response(200, json={"LogicalName": "contact", "EntitySetName": "contacts"})
        assert len(requests) == 2, "a malformed continuation must never be sent"
        body = annotations if isinstance(annotations, str) else json.dumps({"value": [{"fullname": "Alice"}], **annotations})
        return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        patch("azure.identity.ManagedIdentityCredential", autospec=True) as credential,
        patch("elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf", side_effect=_offline_target),
        patch("elspeth.plugins.infrastructure.clients.dataverse.deadline_bound_client", return_value=client),
    ):
        credential.return_value.get_token.return_value.token = "offline"
        yield requests


@pytest.mark.parametrize("cookie", ["page-1", "page-\ud800"], ids=["ordinary", "unpaired-surrogate"])
def test_completed_fetchxml_page_preserves_physical_call(
    landscape_db: LandscapeDB, payload_store: FilesystemPayloadStore, cookie: str
) -> None:
    config, sink = _pipeline(fetchxml=True)
    # Only unused metadata contains the JSON escape, never the row or the UTF-8 transport.
    with _offline_pages({"@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie, "@Microsoft.Dynamics.CRM.morerecords": False}) as requests:
        run = Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)

    assert run.status is RunStatus.COMPLETED
    assert sink.results == [{"fullname": "Alice"}]
    assert len(requests) == 2
    factory = make_factory(landscape_db, payload_store=payload_store)
    reader = factory.execution
    (operation,) = (op for op in reader.get_operations_for_run(run.run_id) if op.operation_type == "source_load")
    metadata, page_call = reader.get_operation_calls(operation.operation_id)
    assert metadata.call_index < page_call.call_index
    assert metadata.request_hash != page_call.request_hash
    assert reader.get_call_response_data(metadata.call_id).state is CallDataState.AVAILABLE
    assert page_call.call_type is CallType.HTTP
    assert page_call.status is CallStatus.SUCCESS
    assert page_call.latency_ms is not None
    assert page_call.request_ref is not None
    request_data = json.loads(payload_store.retrieve(page_call.request_ref))
    assert "fetchXml=" in request_data["url"]
    assert page_call.request_hash == stable_hash(request_data)
    response = reader.get_call_response_data(page_call.call_id)

    def verify_archive() -> None:
        AuditedCallModeSession(
            factory,
            current_run_id="verify",
            source_run_id=run.run_id,
            mode=RunMode.VERIFY,
            coordination_token=CoordinationToken(run_id="verify", worker_id="worker:test", leader_epoch=1),
        )

    if cookie == "page-1":
        assert response.state is CallDataState.AVAILABLE
        assert response.data is not None
        assert response.data["paging_cookie"] == cookie
        assert page_call.response_hash == stable_hash(response.data)
        verify_archive()
    else:
        assert response.state is CallDataState.NEVER_STORED
        assert response.data is None
        assert page_call.response_hash is None
        assert page_call.response_ref is None
        with pytest.raises(AuditIntegrityError, match="no complete response archive") as refused:
            verify_archive()
        assert page_call.call_id in str(refused.value)


@pytest.mark.parametrize(
    "annotations",
    [
        {"@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": "private-\ud800", "@Microsoft.Dynamics.CRM.morerecords": True},
        {"@odata.nextLink": "https://test.crm.dynamics.com/next?token=private-\ud800"},
        {"@odata.nextLink": "https://[private-/next"},
        {"@Microsoft.Dynamics.CRM.morerecords": "private-\ud800"},
    ],
    ids=["required-cookie", "next-link-surrogate", "next-link-authority", "invalid-more-records"],
)
def test_unusable_continuation_preserves_call_and_refuses_truncation(
    landscape_db: LandscapeDB, payload_store: FilesystemPayloadStore, annotations: dict[str, object]
) -> None:
    config, sink = _pipeline(fetchxml="@odata.nextLink" not in annotations)
    with _offline_pages(annotations) as requests, pytest.raises(DataverseClientError) as refused:
        Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)

    invalid_flag = annotations.keys() == {"@Microsoft.Dynamics.CRM.morerecords"}
    assert refused.value.error_category == ("protocol_error" if invalid_flag else "protocol_violation")
    assert not refused.value.retryable
    assert "private-" not in str(refused.value)
    assert len(requests) == 2
    assert sink.results == []
    factory = make_factory(landscape_db, payload_store=payload_store)
    (run,) = factory.run_lifecycle.list_runs()
    assert run.status is RunStatus.FAILED
    metadata, page_call = factory.execution.get_all_operation_calls_for_run(run.run_id)
    assert metadata.status is CallStatus.SUCCESS
    assert page_call.status is CallStatus.ERROR
    assert page_call.latency_ms is not None
    assert page_call.request_ref is not None
    request_data = json.loads(payload_store.retrieve(page_call.request_ref))
    assert "/contacts" in request_data["url"]
    assert page_call.request_hash == stable_hash(request_data)
    assert page_call.error_json is not None
    assert "private-" not in page_call.error_json
    error = json.loads(page_call.error_json)
    assert error["status_code"] == 200
    assert error["reason"] == refused.value.error_category
    assert factory.execution.get_call_response_data(page_call.call_id).state is CallDataState.NEVER_STORED


@pytest.mark.parametrize("deep", [False, True], ids=["ordinary", "below-parser-limit"])
def test_nested_page_retains_physical_call(landscape_db: LandscapeDB, payload_store: FilesystemPayloadStore, deep: bool) -> None:
    # Build the wire document directly. The JSON decoder can accept more
    # nesting than a recursive Python walker of the resulting arrays.
    depth = 3 * sys.getrecursionlimit() // 4 if deep else 2
    body = '{"value":[{"fullname":"Alice","extra":' + "[" * depth + '"private-leaf"' + "]" * depth + "}]}"
    _, parse_error = parse_json_strict(body)
    assert parse_error is None
    config, sink = _pipeline(fetchxml=False)
    refusal: DataverseClientError | None = None
    with _offline_pages(body) as requests:
        try:
            Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)
        except DataverseClientError as exc:
            refusal = exc

    assert len(requests) == 2
    factory = make_factory(landscape_db, payload_store=payload_store)
    (run,) = factory.run_lifecycle.list_runs()
    reader = factory.execution
    (operation,) = (op for op in reader.get_operations_for_run(run.run_id) if op.operation_type == "source_load")
    metadata, page_call = reader.get_operation_calls(operation.operation_id)
    assert metadata.status is CallStatus.SUCCESS
    assert page_call.call_type is CallType.HTTP
    assert page_call.latency_ms is not None
    assert page_call.request_ref is not None
    request_data = json.loads(payload_store.retrieve(page_call.request_ref))
    assert "/contacts" in request_data["url"]
    assert page_call.request_hash == stable_hash(request_data)
    response = factory.execution.get_call_response_data(page_call.call_id)
    if deep:
        assert refusal is not None and not refusal.retryable
        assert refusal.error_category == "protocol_violation"
        assert "Reduce nested fields" in str(refusal)
        assert run.status is RunStatus.FAILED
        assert sink.results == []
        assert page_call.status is CallStatus.ERROR
        assert response.state is CallDataState.NEVER_STORED
        assert page_call.error_json is not None
        assert "private-leaf" not in page_call.error_json
        error = json.loads(page_call.error_json)
        assert error["status_code"] == 200
        assert error["reason"] == refusal.error_category
        return

    assert refusal is None
    assert run.status is RunStatus.COMPLETED
    assert page_call.status is CallStatus.SUCCESS
    assert response.state is CallDataState.AVAILABLE
    assert response.data is not None
    assert response.data["row_count"] == 1
    (row,) = sink.results
    value = row["extra"]
    for _ in range(depth):
        assert isinstance(value, list) and len(value) == 1
        value = value[0]
    assert value == "private-leaf"
