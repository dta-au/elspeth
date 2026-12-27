"""Landscape MCP must distinguish a damaged source contract from an absent lookup."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent
from sqlalchemy import update

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import run_sources_table
from elspeth.mcp.analyzer import LandscapeAnalyzer
from elspeth.mcp.server import create_server
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import RecorderSetup, make_recorder_with_run


@pytest.fixture
def landscape(tmp_path: Path) -> Iterator[tuple[RecorderSetup, LandscapeAnalyzer, Server]]:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    with closing(LandscapeDB.from_url(url)) as db:
        setup = make_recorder_with_run(db=db, run_id="orders", source_plugin_name="csv")
        with closing(LandscapeAnalyzer(url)) as analyzer:
            # Share one real read-only analyzer with the SDK and close it at teardown.
            with patch("elspeth.mcp.server.LandscapeAnalyzer", return_value=analyzer):
                server = create_server(url)
            yield setup, analyzer, server


def _record_contract(setup: RecorderSetup) -> None:
    setup.run_lifecycle.record_run_source(
        source_node_id=setup.source_node_id,
        source_name="orders",
        plugin_name="csv",
        config_hash=fake_sha256("csv"),
        lifecycle_state="exhausted",
        source_schema_json='{"type":"object"}',
        schema_contract=SchemaContract(mode="OBSERVED", fields=(FieldContract("id", "id", int, True, "inferred"),), locked=True),
        coordination_token=setup.coordination_token,
    )


async def _call(server: Server, name: str, run_id: str, field: str = "id") -> tuple[bool, str]:
    arguments = {"run_id": run_id}
    if name == "explain_field":
        arguments["field_name"] = field
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    (item,) = result.content
    assert isinstance(item, TextContent)
    return result.isError, item.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_run_contract", "explain_field"])
@pytest.mark.parametrize("boundary", ["analyzer", "sdk"])
async def test_damaged_source_contract_is_an_integrity_failure(
    landscape: tuple[RecorderSetup, LandscapeAnalyzer, Server], name: str, boundary: str
) -> None:
    setup, analyzer, server = landscape
    _record_contract(setup)
    failed, text = await _call(server, name, setup.run_id)
    assert not failed and json.loads(text)["run_id"] == setup.run_id
    damaged_hash = "f" * 32
    with setup.db.write_connection() as connection:
        assert connection.execute(update(run_sources_table).values(schema_contract_hash=damaged_hash)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="contract hash mismatch"):
        setup.run_lifecycle.get_run_source_resume_records(setup.run_id)
    if boundary == "analyzer":
        with pytest.raises(AuditIntegrityError, match="Landscape source contract integrity check failed") as raised:
            if name == "get_run_contract":
                analyzer.get_run_contract(setup.run_id)
            else:
                analyzer.explain_field(setup.run_id, "id")
        assert isinstance(raised.value.__cause__, AuditIntegrityError)
        assert "contract hash mismatch" in str(raised.value.__cause__)
        assert damaged_hash in str(raised.value.__cause__)
    else:
        failed, text = await _call(server, name, setup.run_id)
        assert failed
        assert text == "Landscape source contract integrity check failed."


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_run_contract", "explain_field"])
async def test_absent_contract_lookups_remain_ordinary_results(
    landscape: tuple[RecorderSetup, LandscapeAnalyzer, Server], name: str
) -> None:
    setup, _, server = landscape
    failed, text = await _call(server, name, "unknown")
    assert not failed and json.loads(text) == {"error": "Run 'unknown' not found"}
    failed, text = await _call(server, name, setup.run_id)
    assert not failed and json.loads(text) == {"error": "Run 'orders' has no contract stored"}
    _record_contract(setup)
    failed, text = await _call(server, "explain_field", setup.run_id, "missing")
    assert not failed and json.loads(text) == {"error": "Field 'missing' not found in contract", "available_fields": ["id"]}
