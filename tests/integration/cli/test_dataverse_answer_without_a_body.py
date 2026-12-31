"""Dataverse reads require a body, including the lookup before a write."""

import json
import socket
import xml.etree.ElementTree as ET
from contextlib import closing
from functools import partial
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, operations_table, rows_table
from elspeth.plugins.infrastructure.clients import dataverse
from tests.fixtures.deployment_options import DATAVERSE_OPTIONS
from tests.integration.cli.test_dataverse_command_line_resume import _ROWS, _dataverse_settings
from tests.integration.cli.test_output_that_cannot_be_reached import _recorded
from tests.unit.plugins.infrastructure.clients.test_dataverse_client import FakeCredential, MockTransport, _fetchxml_paging_annotation

runner = CliRunner()
_CONTACTS = "/api/data/v9.2/contacts"
_FETCH = '<fetch><entity name="contact"><attribute name="fullname"/></entity></fetch>'


def _offline(monkeypatch: pytest.MonkeyPatch, transport: httpx.BaseTransport) -> None:
    # The client resolves the host before handing the pinned request to the transport.
    address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [address])
    monkeypatch.setattr(dataverse.DataverseAuthConfig, "create_credential", lambda self: FakeCredential())
    monkeypatch.setattr(dataverse, "deadline_bound_client", partial(dataverse.deadline_bound_client, transport=transport))


def _source_settings(root: Path, query: str) -> Path:
    source = {
        **DATAVERSE_OPTIONS,
        "auth": {"method": "managed_identity"},
        query: "contact" if query == "entity" else _FETCH,
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
    }
    output = {"path": str(root / "contacts.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
    settings = root / "settings.yaml"
    settings.write_text(
        json.dumps(
            {
                "sources": {"people": {"plugin": "dataverse", "on_success": "out", "options": source}},
                "sinks": {"out": {"plugin": "json", "on_write_failure": "discard", "options": output}},
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        ),
        encoding="utf-8",
    )
    return settings


def _assert_refused_page(root: Path, run_id: str, status_code: int) -> None:
    source_calls = (
        select(calls_table.c.status, calls_table.c.error_json)
        .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
        .where(operations_table.c.run_id == run_id, operations_table.c.operation_type == "source_load")
        .order_by(calls_table.c.call_index)
    )
    rows = select(rows_table.c.source_row_index).where(rows_table.c.run_id == run_id).order_by(rows_table.c.source_row_index)
    with closing(LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)) as db, db.connection() as conn:
        calls = conn.execute(source_calls).all()
        assert conn.execute(rows).scalars().all() == [0, 1]
    assert [call.status for call in calls] == ["success", "success", "error"]
    error_json = calls[-1].error_json
    error = json.loads(error_json)
    assert error["status_code"] == status_code
    assert f"HTTP {status_code}" in error["message"]
    assert "MARK-7" not in error_json


@pytest.mark.parametrize("query", ["entity", "fetch_xml"])
@pytest.mark.parametrize(
    "answer",
    [
        200,
        204,
        205,
        "last_row",
        "empty_page",
        pytest.param({}, id="empty_object"),
        pytest.param({"@odata.context": "x"}, id="context"),
        pytest.param({"error": {"code": "0x1", "message": "busy"}}, id="error"),
        pytest.param({"MARK-7k": 1, "error": {"code": "MARK-7e", "message": "MARK-7f"}}, id="marked"),
    ],
)
def test_second_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str, answer: int | str | dict[str, object]) -> None:
    first_rows = [{"fullname": "Ada"}, {"fullname": "Grace"}]
    first: dict[str, object] = {"value": first_rows}
    if query == "entity":
        first["@odata.nextLink"] = f"{DATAVERSE_OPTIONS['environment_url']}{_CONTACTS}?page=2"
    else:
        first["@Microsoft.Dynamics.CRM.morerecords"] = True
        first["@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"] = _fetchxml_paging_annotation("<cookie/>")
    last = [{"fullname": "Lin"}] if answer == "last_row" else []
    if isinstance(answer, int):
        response = httpx.Response(answer)
    else:
        response = httpx.Response(200, json=answer if isinstance(answer, dict) else {"value": last})
    transport = MockTransport(
        [
            httpx.Response(200, json={"LogicalName": "contact", "EntitySetName": "contacts"}),
            httpx.Response(200, json=first),
            response,
        ]
    )
    _offline(monkeypatch, transport)
    result = runner.invoke(app, ["run", "--settings", str(_source_settings(tmp_path, query)), "--execute"])

    assert [r.method for r in transport.requests] == ["GET", "GET", "GET"], result.output
    metadata, page_one, page_two = transport.requests
    assert "EntityDefinitions" in metadata.url.path
    assert page_one.url.path == page_two.url.path == _CONTACTS
    if query == "entity":
        assert page_two.url.params["page"] == "2"
    else:
        assert ET.fromstring(page_two.url.params["fetchXml"]).attrib["page"] == "2"
    run_id, status, _ = _recorded(tmp_path)
    output = tmp_path / "contacts.jsonl"
    if not isinstance(answer, str):
        assert result.exit_code != 0, result.output
        assert status == "failed"
        if isinstance(answer, int):
            assert f"HTTP {answer} with no body" in result.stderr
        else:
            assert "page 2 returned HTTP 200 without a 'value' array" in result.stderr
        assert "MARK-7" not in result.stdout and "MARK-7" not in result.stderr
        _assert_refused_page(tmp_path, run_id, response.status_code)
        if output.exists():
            written = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
            assert written == first_rows[: len(written)]
    else:
        assert result.exit_code == 0, result.output
        assert status == "completed"
        lines = output.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [*first_rows, *last]


def test_empty_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = MockTransport([httpx.Response(200)])
    _offline(monkeypatch, transport)
    result = runner.invoke(app, ["run", "--settings", str(_source_settings(tmp_path, "entity")), "--execute"])

    assert result.exit_code != 0, result.output
    (request,) = transport.requests
    assert request.method == "GET" and "EntityDefinitions" in request.url.path
    assert "HTTP 200 with no body" in result.stderr
    assert _recorded(tmp_path)[1] == "failed"


@pytest.mark.parametrize("status", [200, 204, 205, 404])
def test_lookup_before_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(status if len(requests) == 1 else 404)
        assert request.method == "PATCH"
        return httpx.Response(204)

    _offline(monkeypatch, httpx.MockTransport(answer))
    options = ["--settings", str(_dataverse_settings(tmp_path)), "--execute"]
    result = runner.invoke(app, ["run", *options])
    if status != 404:
        assert result.exit_code != 0, result.output
        assert [r.method for r in requests] == ["GET"]
        assert f"HTTP {status}" in result.stderr
        run_id, state, ends = _recorded(tmp_path, lapse_leases=True)
        assert (state, ends) == ("failed", [])
        result = runner.invoke(app, ["resume", run_id, *options])

    assert result.exit_code == 0, result.output
    assert _recorded(tmp_path)[1:] == ("completed", ["default_flow"] * len(_ROWS))
    expected = [(method, f"{_CONTACTS}(emailaddress1='{key}')") for key in _ROWS for method in ("GET", "PATCH")]
    if status != 404:
        expected.insert(0, expected[0])
    assert [(r.method, r.url.path) for r in requests] == expected
    assert [json.loads(r.content) for r in requests if r.method == "PATCH"] == [
        {"emailaddress1": key, "fullname": key.upper()} for key in _ROWS
    ]
