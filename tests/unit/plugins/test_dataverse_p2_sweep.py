"""Dataverse P2 sweep findings, 20261111-plugins-review.

Each section drives the real ``DataverseClient`` (or the real plugin) against
a fake Dataverse endpoint that follows the documented Web API contract, so a
test fails when the code disagrees with the service rather than with a mock.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest

from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClient
from tests.fixtures.deployment_options import DATAVERSE_OPTIONS

ENV_URL = DATAVERSE_OPTIONS["environment_url"]
_ENV_HOST = str(urllib.parse.urlsplit(ENV_URL).hostname)
FORMATTED_VALUE = "OData.Community.Display.V1.FormattedValue"
AUTH = {
    "method": "service_principal",
    "tenant_id": "test-tenant",
    "client_id": "test-client",
    "client_secret": "test-secret",
}


class _FakeCredential:
    def get_token(self, *_scopes: str) -> SimpleNamespace:
        return SimpleNamespace(token="fake-token")


def _ssrf_safe(url: str) -> SSRFSafeRequest:
    parsed = urllib.parse.urlparse(url)
    hostname = parsed.hostname or "localhost"
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return SSRFSafeRequest(
        original_url=url,
        resolved_ip="127.0.0.1",
        host_header=hostname,
        port=parsed.port or (443 if parsed.scheme == "https" else 80),
        path=path,
        scheme=parsed.scheme,
        bare_hostname=hostname,
    )


@pytest.fixture(autouse=True)
def _bypass_ssrf_dns() -> Iterator[None]:
    with patch(
        "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
        side_effect=lambda url, **_kwargs: _ssrf_safe(url),
    ):
        yield


def _requested_annotations(request: httpx.Request) -> set[str]:
    """Annotation names a request asks for via ``Prefer: odata.include-annotations``."""
    prefer = request.headers.get("prefer")
    if prefer is None:
        return set()
    names: set[str] = set()
    for preference in prefer.split(";"):
        key, _, value = preference.strip().partition("=")
        if key.strip() == "odata.include-annotations":
            names |= {name.strip() for name in value.strip().strip('"').split(",") if name.strip()}
    return names


def _annotation_requested(request: httpx.Request, name: str) -> bool:
    names = _requested_annotations(request)
    namespace = name.rsplit(".", 1)[0]
    return "*" in names or name in names or f"{namespace}.*" in names


class _FakeDataverse(httpx.BaseTransport):
    """Answers like Dataverse: annotations appear only when the request asks for them."""

    def __init__(self, handler: Callable[[httpx.Request], dict[str, Any]]) -> None:
        self._handler = handler
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json=self._handler(request))


def _client(transport: httpx.BaseTransport, **kwargs: Any) -> DataverseClient:
    client = DataverseClient(environment_url=ENV_URL, credential=cast(Any, _FakeCredential()), **kwargs)
    client._client.close()
    client._client = httpx.Client(transport=transport, timeout=30.0)
    return client


def _source_context() -> SimpleNamespace:
    recorded: list[dict[str, Any]] = []

    def record_call(**kwargs: Any) -> None:
        recorded.append(kwargs)

    def record_validation_error(**_kwargs: Any) -> None:
        return None

    return SimpleNamespace(
        run_id="run-1",
        node_id="source-node",
        operation_id="op-1",
        call_mode_session=None,
        landscape=None,
        telemetry_emit=lambda *_args, **_kwargs: None,
        record_call=record_call,
        record_validation_error=record_validation_error,
        recorded=recorded,
    )


def _contact_row(request: httpx.Request, contactid: str) -> dict[str, Any]:
    row: dict[str, Any] = {"@odata.etag": 'W/"1"', "contactid": contactid, "statecode": 0}
    if _annotation_requested(request, FORMATTED_VALUE):
        row[f"statecode@{FORMATTED_VALUE}"] = "Active"
    return row


def _metadata_or(request: httpx.Request, data: Callable[[httpx.Request], dict[str, Any]]) -> dict[str, Any]:
    if "EntityDefinitions" in request.url.path:
        return {"LogicalName": "contact", "EntitySetName": "contacts"}
    return data(request)


# ---------------------------------------------------------------------------
# Finding #47: include_formatted_values never asks for FormattedValue annotations
# ---------------------------------------------------------------------------


def _load_rows(config: dict[str, Any], transport: _FakeDataverse, **client_kwargs: Any) -> tuple[list[Any], SimpleNamespace]:
    from elspeth.plugins.sources.dataverse import DataverseSource

    source = DataverseSource(config)
    source._client = _client(transport, **client_kwargs)
    ctx = _source_context()
    try:
        rows = list(source.load(cast(Any, ctx)))
    finally:
        source.close()
    return rows, ctx


def _odata_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "environment_url": ENV_URL,
        "auth": AUTH,
        "entity": "contact",
        "schema": {"mode": "observed"},
        "on_validation_failure": "quarantine",
    }
    config.update(overrides)
    return config


def test_formatted_values_are_requested_on_every_odata_page() -> None:
    """Every data page (initial and nextLink) asks for FormattedValue, and the rows carry it."""
    next_link = f"{ENV_URL}/api/data/v9.2/contacts?$skiptoken=page2"

    def data(request: httpx.Request) -> dict[str, Any]:
        if "skiptoken" in str(request.url):
            return {"value": [_contact_row(request, "2")]}
        return {"value": [_contact_row(request, "1")], "@odata.nextLink": next_link}

    transport = _FakeDataverse(lambda request: _metadata_or(request, data))
    hook_calls: list[tuple[str, dict[str, str]]] = []
    rows, ctx = _load_rows(
        _odata_config(include_formatted_values=True),
        transport,
        before_request=lambda url, extra: hook_calls.append((url, dict(extra))),
    )

    # Observed-schema field normalization folds "statecode__formatted" to "statecode_formatted".
    assert [source_row.row.get("statecode_formatted") for source_row in rows] == ["Active", "Active"]
    data_requests = [request for request in transport.requests if "EntityDefinitions" not in request.url.path]
    assert len(data_requests) == 2
    for request in data_requests:
        assert _annotation_requested(request, FORMATTED_VALUE), f"no FormattedValue Prefer on {request.url}"
    # The audited request headers carry the Prefer header that was sent.
    data_calls = [call for call in ctx.recorded if "EntityDefinitions" not in str(call["request_data"]["url"])]
    assert len(data_calls) == 2
    for call, request in zip(data_calls, data_requests, strict=True):
        assert call["request_data"]["headers"]["Prefer"] == request.headers["prefer"]
    # VERIFY preflight sees the same non-auth headers the request sends.
    data_hook_calls = [extra for url, extra in hook_calls if "EntityDefinitions" not in url]
    assert data_hook_calls
    for extra in data_hook_calls:
        assert extra.get("Prefer") == data_requests[0].headers["prefer"]


def test_formatted_values_not_requested_when_option_is_off() -> None:
    transport = _FakeDataverse(lambda request: _metadata_or(request, lambda r: {"value": [_contact_row(r, "1")]}))
    rows, _ctx = _load_rows(_odata_config(include_formatted_values=False), transport)

    assert len(rows) == 1
    data_requests = [request for request in transport.requests if "EntityDefinitions" not in request.url.path]
    assert not _annotation_requested(data_requests[0], FORMATTED_VALUE)


def test_fetchxml_formatted_values_share_one_prefer_header_with_paging_annotations() -> None:
    def data(request: httpx.Request) -> dict[str, Any]:
        return {"value": [_contact_row(request, "1")]}

    transport = _FakeDataverse(lambda request: _metadata_or(request, data))
    config = _odata_config(include_formatted_values=True)
    del config["entity"]
    config["fetch_xml"] = '<fetch count="5"><entity name="contact"><attribute name="statecode"/></entity></fetch>'
    rows, _ctx = _load_rows(config, transport)

    assert [source_row.row.get("statecode_formatted") for source_row in rows] == ["Active"]
    data_request = next(request for request in transport.requests if "fetchXml" in str(request.url))
    assert len(data_request.headers.get_list("prefer")) == 1
    assert _annotation_requested(data_request, FORMATTED_VALUE)
    assert _annotation_requested(data_request, "Microsoft.Dynamics.CRM.fetchxmlpagingcookie")
    assert _annotation_requested(data_request, "Microsoft.Dynamics.CRM.morerecords")


@pytest.mark.parametrize(
    "annotation_key",
    [
        "_parentcustomerid_value@Microsoft.Dynamics.CRM.lookuplogicalname",
        "_parentcustomerid_value@Microsoft.Dynamics.CRM.associatednavigationproperty",
        "birthdate@odata.type",
        "@odata.etag",
        "@Microsoft.Dynamics.CRM.totalrecordcount",
    ],
)
def test_property_level_annotations_are_stripped(annotation_key: str) -> None:
    from elspeth.plugins.sources.dataverse import DataverseSource

    source = DataverseSource(_odata_config(include_formatted_values=True))
    cleaned = source._strip_odata_metadata({"contactid": "1", annotation_key: "x"})
    assert cleaned == {"contactid": "1"}


# ---------------------------------------------------------------------------
# Finding #74: nextLink not held to HTTPS and the configured environment host
# ---------------------------------------------------------------------------


def _follow_next_link(next_link: str) -> tuple[_FakeDataverse, Exception | None]:
    def data(request: httpx.Request) -> dict[str, Any]:
        if "skiptoken" in str(request.url):
            return {"value": [{"accountid": "2"}]}
        return {"value": [{"accountid": "1"}], "@odata.nextLink": next_link}

    transport = _FakeDataverse(data)
    client = _client(transport)
    try:
        list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))
    except Exception as exc:
        return transport, exc
    finally:
        client.close()
    return transport, None


@pytest.mark.parametrize(
    "next_link",
    [
        pytest.param(f"http://{_ENV_HOST}/api/data/v9.2/accounts?$skiptoken=2", id="plaintext-same-host"),
        pytest.param("https://attacker.crm.dynamics.com/api/data/v9.2/accounts?$skiptoken=2", id="other-tenant-same-family"),
        pytest.param(f"https://{_ENV_HOST.replace('.crm.', '.crm4.', 1)}/api/data/v9.2/accounts?$skiptoken=2", id="other-region-host"),
        pytest.param(f"https://{_ENV_HOST}:8443/api/data/v9.2/accounts?$skiptoken=2", id="other-port"),
    ],
)
def test_next_link_off_the_environment_origin_is_rejected_before_sending_the_token(next_link: str) -> None:
    from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError

    transport, error = _follow_next_link(next_link)

    assert len(transport.requests) == 1, "the bearer token was sent to the nextLink"
    assert isinstance(error, DataverseClientError)
    assert error.error_category == "ssrf_rejected"
    assert error.retryable is False


@pytest.mark.parametrize(
    "next_link",
    [
        pytest.param(f"{ENV_URL}/api/data/v9.2/accounts?$skiptoken=2", id="same-origin"),
        pytest.param(f"https://{_ENV_HOST.capitalize()}:443/api/data/v9.2/accounts?$skiptoken=2", id="same-origin-explicit-port"),
    ],
)
def test_next_link_on_the_environment_origin_is_followed(next_link: str) -> None:
    transport, error = _follow_next_link(next_link)

    assert error is None
    assert len(transport.requests) == 2


# ---------------------------------------------------------------------------
# Finding #83: sink guidance promises row diversion that no real error reaches
# ---------------------------------------------------------------------------


class _RejectingDataverse(httpx.BaseTransport):
    """Answers every PATCH with a documented Dataverse OData error body."""

    def __init__(self, status_code: int) -> None:
        self._status_code = status_code
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {"error": {"code": "0x80040237", "message": "A record with matching key values already exists."}}
        return httpx.Response(self._status_code, json=body)


def _effect_fixture(sink: Any, rows: tuple[dict[str, object], ...]) -> tuple[Any, Any, Any]:
    from elspeth.contracts.sink_effects import (
        SinkEffectInspectionRequest,
        SinkEffectPipelineMembersInput,
        SinkEffectPrepareRequest,
    )
    from tests.unit.plugins.sinks.test_dataverse_sink import _effect_member, _restricted_effect_context

    members = tuple(_effect_member(index, row) for index, row in enumerate(rows))
    effect_input = SinkEffectPipelineMembersInput(members, members, len(members))
    ctx = _restricted_effect_context()
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), ctx)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), ctx)
    return plan, effect_input, ctx


@pytest.mark.parametrize("status_code", [400, 404, 409, 412, 422])
def test_sink_guidance_matches_what_a_row_level_4xx_does(status_code: int) -> None:
    from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
    from elspeth.plugins.sinks.dataverse import DataverseSink
    from tests.fixtures.base_classes import inject_write_failure
    from tests.unit.plugins.sinks.test_dataverse_sink import _config

    sink = inject_write_failure(DataverseSink(_config()), "quarantine")
    transport = _RejectingDataverse(status_code)
    sink._client = _client(transport)
    plan, effect_input, ctx = _effect_fixture(sink, ({"email": "a@example.com", "name": "Alice"},))

    # Behaviour against a real client: the 4xx raises and aborts the effect.
    with pytest.raises(DataverseClientError) as excinfo:
        sink.commit_member_effect(plan, effect_input.members[0], effect_input, ctx)
    assert excinfo.value.status_code == status_code
    assert len(transport.requests) == 1

    # Guidance given to operators and the planner must say the same.
    assistance = DataverseSink.get_agent_assistance()
    assert assistance is not None
    hints = assistance.composer_hints
    assert not any("divert" in hint.text for hint in hints), "guidance promises a row diversion that cannot happen"
    status_hints = [hint.text for hint in hints if str(status_code) in hint.text]
    assert status_hints, f"no guidance covers HTTP {status_code}"
    assert all("raise" in hint for hint in status_hints)


# ---------------------------------------------------------------------------
# Finding #84: reconcile reports 'divergent' for every member with a lookup
# ---------------------------------------------------------------------------

_ACCOUNT_GUID = "8A5F1C2E-3B4D-4E6F-9A0B-1C2D3E4F5A6B"
_REGION_GUID = "11111111-2222-3333-4444-555555555555"
# Navigation property -> lookup attribute logical name, as Dataverse defines
# them: the polymorphic customer lookup's navigation property names the target
# table, and a custom lookup's navigation property keeps its schema-name case.
_NAVIGATION_TO_ATTRIBUTE = {"parentcustomerid_account": "parentcustomerid", "new_RegionId": "new_regionid"}
_NAVIGATION_PROPERTY = "Microsoft.Dynamics.CRM.associatednavigationproperty"
_LOOKUP_LOGICAL_NAME = "Microsoft.Dynamics.CRM.lookuplogicalname"


class _StoringDataverse(httpx.BaseTransport):
    """Stores PATCH bodies and answers GET the way Dataverse retrieves a record.

    A GET never echoes ``<nav>@odata.bind``: the lookup comes back as
    ``_<attribute>_value`` holding the lower-case GUID, with its navigation
    property and target table as annotations only when the request asks for
    them.
    """

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = request.url.path
        if request.method == "PATCH":
            self.records[key] = dict(httpx.Response(200, content=request.content).json())
            return httpx.Response(204)
        if key not in self.records:
            return httpx.Response(404, json={"error": {"code": "0x80040217", "message": "Not found"}})
        record: dict[str, Any] = {"@odata.context": "ctx", "@odata.etag": 'W/"7"', "contactid": "c0ffee00-0000-0000-0000-000000000001"}
        for field, value in self.records[key].items():
            navigation, bind, _ = field.partition("@odata.bind")
            if not bind:
                record[field] = value
                continue
            attribute = _NAVIGATION_TO_ATTRIBUTE[navigation]
            entity, _, guid = value.strip("/").rstrip(")").partition("(")
            value_key = f"_{attribute}_value"
            record[value_key] = guid.lower()
            if _annotation_requested(request, _NAVIGATION_PROPERTY):
                record[f"{value_key}@{_NAVIGATION_PROPERTY}"] = navigation
            if _annotation_requested(request, _LOOKUP_LOGICAL_NAME):
                record[f"{value_key}@{_LOOKUP_LOGICAL_NAME}"] = entity.rstrip("s")
        return httpx.Response(200, json=record)


def _lookup_sink(transport: httpx.BaseTransport) -> Any:
    from elspeth.plugins.sinks.dataverse import DataverseSink
    from tests.fixtures.base_classes import inject_write_failure
    from tests.unit.plugins.sinks.test_dataverse_sink import _config

    sink = inject_write_failure(
        DataverseSink(
            _config(
                field_mapping={"email": "emailaddress1", "name": "fullname", "account": "parentcustomerid", "region": "new_regionid"},
                lookups={
                    "account": {"target_entity": "accounts", "target_field": "parentcustomerid_account"},
                    "region": {"target_entity": "new_regions", "target_field": "new_RegionId"},
                },
            )
        )
    )
    sink._client = _client(transport)
    return sink


def _reconcile_after_commit(rows: tuple[dict[str, object], ...], *, tamper: Callable[[_StoringDataverse], None] | None = None) -> Any:
    transport = _StoringDataverse()
    sink = _lookup_sink(transport)
    plan, effect_input, ctx = _effect_fixture(sink, rows)
    member = effect_input.members[0]
    sink.commit_member_effect(plan, member, effect_input, ctx)
    if tamper is not None:
        tamper(transport)
    # Response-lost recovery: a fresh sink reconciles the same plan.
    recovered = _lookup_sink(transport)
    return recovered.reconcile_member_effect(plan, member, effect_input, ctx), transport


def _classification(result: Any) -> str:
    from elspeth.contracts.freeze import deep_thaw

    return cast(str, deep_thaw(result.evidence)["classification"])


def test_reconcile_recognises_an_exact_write_with_lookups() -> None:
    from elspeth.contracts.sink_effects import SinkEffectReconcileKind

    result, transport = _reconcile_after_commit(
        ({"email": "a@example.com", "name": "Alice", "account": _ACCOUNT_GUID, "region": _REGION_GUID},)
    )

    assert (result.kind, _classification(result)) == (SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR, "exact")
    assert transport.requests[-1].method == "GET"


def test_reconcile_with_a_null_lookup_is_exact() -> None:
    from elspeth.contracts.sink_effects import SinkEffectReconcileKind

    result, _transport = _reconcile_after_commit(({"email": "a@example.com", "name": "Alice", "account": _ACCOUNT_GUID, "region": None},))

    assert result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR


def test_reconcile_still_reports_a_lookup_bound_to_another_record_as_divergent() -> None:
    from elspeth.contracts.sink_effects import SinkEffectReconcileKind

    def rebind(transport: _StoringDataverse) -> None:
        (record,) = transport.records.values()
        record["parentcustomerid_account@odata.bind"] = "/accounts(99999999-9999-9999-9999-999999999999)"

    result, _transport = _reconcile_after_commit(
        ({"email": "a@example.com", "name": "Alice", "account": _ACCOUNT_GUID, "region": _REGION_GUID},),
        tamper=rebind,
    )

    assert (result.kind, _classification(result)) == (SinkEffectReconcileKind.UNKNOWN, "divergent")


def test_reconcile_still_reports_a_missing_lookup_as_divergent() -> None:
    from elspeth.contracts.sink_effects import SinkEffectReconcileKind

    def unbind(transport: _StoringDataverse) -> None:
        (record,) = transport.records.values()
        del record["new_RegionId@odata.bind"]

    result, _transport = _reconcile_after_commit(
        ({"email": "a@example.com", "name": "Alice", "account": _ACCOUNT_GUID, "region": _REGION_GUID},),
        tamper=unbind,
    )

    assert (result.kind, _classification(result)) == (SinkEffectReconcileKind.UNKNOWN, "divergent")
