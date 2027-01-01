"""A Web run writes through an output that names a secret, and the secret stays in the server's environment."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.plugins.sinks import database_sink
from elspeth.plugins.sinks import dataverse as dataverse_sink
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.credential_search import files_holding
from tests.integration.cli.test_dataverse_command_line_resume import StoredTable
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_a_promised_column_costs_only_its_rows import _Session, _session
from tests.unit.plugins.sinks.test_dataverse_sink import _ENV_URL

_CREDENTIAL = "only-in-the-environment-Zq7"
_REFERENCE = {"secret_ref": "OUTPUT_SECRET"}
FIELDS = {"mode": "fixed", "fields": ["email: str", "name: str"]}


@asynccontextmanager
async def session_with_output(
    data: Path, plugin: str, option: str, options: dict[str, object], *, rows: bytes = b"a,A\nb,B\n"
) -> AsyncIterator[_Session]:
    """A session whose pipeline writes two people to one output, which may name OUTPUT_SECRET in ``option``."""
    rule = SecretWiringRuleSettings(secret="OUTPUT_SECRET", component_type="sink", plugin=plugin, option_key=option)
    settings: dict[str, Any] = {
        "plugin_allowlist": (f"sink:{plugin}",),
        "server_secret_allowlist": ("OUTPUT_SECRET",),
        "secret_wiring_allowlist": (rule,),
    }
    async with _session(data, **settings) as session:
        source = await session.upload("in.csv", b"email,name\n" + rows, "text/csv")
        state = CompositionState(
            source=SourceSpec(plugin="csv", on_success="out", options={**source, "schema": FIELDS}, on_validation_failure="discard"),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin=plugin, options=options, on_write_failure="discard"),),
            metadata=PipelineMetadata(name="People", description="One source and one table."),
            version=1,
        ).to_dict()
        await _save_composition_state_with_compose_authority(
            session.app.state.session_service,
            UUID(session.session_id),
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=state["edges"],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )
        yield session


async def approved_run(session: _Session) -> dict[str, Any]:
    """Run the pipeline after the user approved that it reads the secret."""
    status, asked = await session.request("POST", f"/api/sessions/{session.session_id}/execute")
    assert status == 428, asked
    return await session.finished_run(secret_ack_token=asked["detail"]["secret_guard"]["ack_token"])


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    folder = tmp_path / "data"
    folder.mkdir()
    return folder


@pytest.mark.asyncio
async def test_a_web_run_writes_through_a_secret_reference(data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTPUT_SECRET", _CREDENTIAL)
    table = tmp_path / "table"
    table.mkdir()
    monkeypatch.setattr(dataverse_sink, "DataverseClient", lambda **_options: StoredTable(table))
    auth = {"method": "service_principal", "tenant_id": "tenant-of-the-output", "client_id": "client", "client_secret": _REFERENCE}
    options: dict[str, object] = {
        "environment_url": _ENV_URL,
        "auth": auth,
        "entity": "contacts",
        "alternate_key": "emailaddress1",
        "field_mapping": {"email": "emailaddress1", "name": "fullname"},
        "schema": FIELDS,
    }
    async with session_with_output(data, "dataverse", "auth.client_secret", options) as session:
        run = await approved_run(session)

    assert run["status"] == "completed", run
    assert json.loads((table / "table.json").read_text()).keys() == {"a", "b"}
    assert files_holding(data, _CREDENTIAL) == set()
    assert "runs" in files_holding(data, "tenant-of-the-output")


@pytest.mark.asyncio
async def test_a_reference_to_an_unsupported_database_is_refused_before_the_run(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTPUT_SECRET", f"mysql://writer:{_CREDENTIAL}@records.example.org/results")  # secret-scan: allow-this-line
    ledger = {"table": "_elspeth_sink_effects", "schema_version": 1, "permissions": ["select", "insert"]}
    options: dict[str, object] = {"url": _REFERENCE, "table": "people", "schema": FIELDS, "effect_ledger": ledger}
    reached: list[object] = []
    monkeypatch.setattr(database_sink, "create_engine", lambda *args, **_options: reached.append(args))
    async with session_with_output(data, "database", "url", options) as session:
        status, refused = await session.request("POST", f"/api/sessions/{session.session_id}/execute")
        runs = await session.request("GET", f"/api/sessions/{session.session_id}/runs")

    assert status == 422, refused
    assert "unsupported_driver" in json.dumps(refused)
    assert _CREDENTIAL not in json.dumps(refused)
    assert runs == (200, [])
    assert reached == []
    assert files_holding(data, _CREDENTIAL) == set()
