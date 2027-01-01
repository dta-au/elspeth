"""Dataverse source paging through settings, HTTP and call recording."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import quote
from xml.etree import ElementTree

import httpx
import pytest
import respx
import yaml

from elspeth.contracts import CallStatus, SourceRow
from elspeth.contracts.audited_url import fingerprint_url
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClient, DataverseClientError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sources.dataverse import DataverseSourceConfig
from elspeth.web.composer.tools._common import _prevalidate_source
from tests.unit.plugins.sources import test_dataverse_source as dv

_MORE = "@Microsoft.Dynamics.CRM.morerecords"
_COOKIE = "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"
_CONTACTS = f"{dv.VALID_ENV_URL}/api/data/v9.2/contacts"


def _fetchxml(attributes: str) -> str:
    return f'<fetch count="2" {attributes}><entity name="contact"><attribute name="n"/></entity></fetch>'


@pytest.mark.parametrize("attributes", ['page="3"', 'page="1" paging-cookie="abc"', 'paging-cookie=""'])
def test_yaml_and_composer_refuse_authored_fetchxml_continuations(attributes: str) -> None:
    config = dv._fetchxml_config(fetch_xml=_fetchxml(attributes))
    composer = _prevalidate_source("dataverse", config)
    with pytest.raises(PluginConfigError) as refusal:
        DataverseSourceConfig.from_dict(yaml.safe_load(yaml.safe_dump(config)))
    assert composer is not None
    for message in (str(refusal.value), composer):
        assert "ELSPETH" in message and "pag" in message.lower()


@contextmanager
def _offline_source(config: dict[str, object]) -> Iterator[tuple[Iterator[SourceRow], dv._SourceContextFake]]:
    source = dv._make_source(config)
    ctx = dv._mock_source_context()
    with (
        patch("azure.identity.ClientSecretCredential", new=dv._client_secret_credential_factory),
        patch.object(DataverseClient, "_validate_url_ssrf", side_effect=dv._make_ssrf_safe),
        respx.mock,
    ):
        respx.get(path__startswith="/api/data/v9.2/EntityDefinitions").respond(
            200, json={"LogicalName": "contact", "EntitySetName": "contacts"}
        )
        source.on_start(dv._mock_lifecycle_context())
        try:
            yield source.load(ctx), ctx
        finally:
            source.close()


@pytest.mark.parametrize("attributes", ["", 'page="1"'])
def test_fetchxml_count_reads_every_row_from_the_first_page(attributes: str) -> None:
    config = dv._fetchxml_config(fetch_xml=_fetchxml(attributes))
    assert _prevalidate_source("dataverse", config) is None
    settings = yaml.safe_load(yaml.safe_dump(config))
    assert DataverseSourceConfig.from_dict(settings).fetch_xml == config["fetch_xml"]
    requested: list[int] = []

    def contacts(request: httpx.Request) -> httpx.Response:
        root = ElementTree.fromstring(request.url.params["fetchXml"])
        size = int(root.attrib["count"])
        page = int(root.get("page", "1"))
        requested.append(page)
        assert page == len(requested)
        data = [{"n": n} for n in range(1, 11)]
        body: dict[str, object] = {"value": data[(page - 1) * size : page * size]}
        if page * size < len(data):
            cookie = quote(quote(f'<cookie page="{page}"/>', safe=""), safe="")
            body[_MORE] = True
            body[_COOKIE] = f'<cookie pagenumber="{page + 1}" pagingcookie="{cookie}" istracking="False" />'
        return httpx.Response(200, json=body)

    with _offline_source(settings) as (rows, _):
        respx.get(path="/api/data/v9.2/contacts").mock(side_effect=contacts)
        assert [row.row["n"] for row in rows] == list(range(1, 11))
    assert requested == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(
    ("annotations", "continues"),
    [
        ({}, False),
        ({_MORE: False, _COOKIE: "last"}, False),
        ({_MORE: True}, True),
        ({_MORE: "true"}, True),
        ({_COOKIE: "continuation"}, True),
    ],
)
def test_odata_page_without_a_link_is_admitted_only_if_final(annotations: dict[str, object], continues: bool, empty: bool) -> None:
    data = [] if empty else [{"contactid": "one"}]
    with _offline_source(dv._base_config()) as (rows, ctx):
        route = respx.get(path="/api/data/v9.2/contacts").respond(200, json={"value": data, **annotations})
        if continues:
            with pytest.raises(DataverseClientError) as failure:
                next(rows)
            assert failure.value.error_category == "protocol_violation"
            assert not failure.value.retryable
        else:
            assert [row.row for row in rows] == data
        assert route.call_count == 1
    metadata, page = (call.kwargs for call in ctx.record_call.call_args_list)
    assert metadata["status"] is CallStatus.SUCCESS
    assert page["request_data"]["url"] == fingerprint_url(_CONTACTS)
    if continues:
        assert page["status"] is CallStatus.ERROR
        assert page["error"]["reason"] == "protocol_violation"
        assert page["error"]["status_code"] == 200
    else:
        assert page["status"] is CallStatus.SUCCESS


def test_odata_continuation_error_belongs_to_the_page_that_promised_more() -> None:
    second_url = f"{_CONTACTS}?page=2"
    with _offline_source(dv._base_config()) as (rows, ctx):
        respx.get(path="/api/data/v9.2/contacts").mock(
            side_effect=[
                httpx.Response(200, json={"value": [{"contactid": "one"}], _MORE: True, "@odata.nextLink": second_url}),
                httpx.Response(200, json={"value": [{"contactid": "two"}], _MORE: True}),
            ]
        )
        assert next(rows).row == {"contactid": "one"}
        with pytest.raises(DataverseClientError) as failure:
            next(rows)
    assert failure.value.request_url == second_url
    metadata, first, second = (call.kwargs for call in ctx.record_call.call_args_list)
    assert metadata["status"] is first["status"] is CallStatus.SUCCESS
    assert second["status"] is CallStatus.ERROR
    assert second["request_data"]["url"] == fingerprint_url(second_url)
    assert second["error"]["status_code"] == 200
    assert second["error"]["reason"] == "protocol_violation"


@pytest.mark.parametrize("received", [1, 2])
def test_a_reached_top_needs_no_further_page(received: int) -> None:
    data = [{"contactid": str(number)} for number in range(received)]
    with _offline_source(dv._base_config(top=2)) as (rows, _):
        respx.get(path="/api/data/v9.2/contacts").respond(200, json={"value": data, _MORE: True})
        if received == 2:
            assert [row.row for row in rows] == data
        else:
            with pytest.raises(DataverseClientError, match="without providing"):
                list(rows)
