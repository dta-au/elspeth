"""A Web run writes through an output that names a secret, and the secret stays in the server's environment."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from elspeth.plugins.sinks import dataverse as dataverse_sink
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.credential_search import files_holding
from tests.integration.cli.test_dataverse_command_line_resume import StoredTable
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_a_promised_column_costs_only_its_rows import _session
from tests.unit.plugins.sinks.test_dataverse_sink import _ENV_URL

_CREDENTIAL = "only-in-the-environment-Zq7"


@pytest.mark.asyncio
async def test_a_web_run_writes_through_a_secret_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("OUTPUT_SECRET", _CREDENTIAL)
    table = tmp_path / "table"
    table.mkdir()
    monkeypatch.setattr(dataverse_sink, "DataverseClient", lambda **_options: StoredTable(table))
    data = tmp_path / "data"
    data.mkdir()
    rule = SecretWiringRuleSettings(secret="OUTPUT_SECRET", component_type="sink", plugin="dataverse", option_key="auth.client_secret")
    settings = {
        "plugin_allowlist": ("sink:dataverse",),
        "server_secret_allowlist": ("OUTPUT_SECRET",),
        "secret_wiring_allowlist": (rule,),
    }
    fields = {"mode": "fixed", "fields": ["email: str", "name: str"]}
    async with _session(data, **settings) as session:
        path = await session.upload("in.csv", b"email,name\na,A\nb,B\n", "text/csv")
        auth = {"method": "service_principal", "tenant_id": "tenant-of-the-output", "client_id": "client"}
        options = {
            "environment_url": _ENV_URL,
            "auth": auth | {"client_secret": {"secret_ref": "OUTPUT_SECRET"}},
            "entity": "contacts",
            "alternate_key": "emailaddress1",
            "field_mapping": {"email": "emailaddress1", "name": "fullname"},
            "schema": fields,
        }
        state = CompositionState(
            source=SourceSpec(plugin="csv", on_success="out", options={"path": path, "schema": fields}, on_validation_failure="discard"),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="dataverse", options=options, on_write_failure="discard"),),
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
        status, asked = await session.request("POST", f"/api/sessions/{session.session_id}/execute")
        assert status == 428, asked

        run = await session.finished_run(secret_ack_token=asked["detail"]["secret_guard"]["ack_token"])

    assert run["status"] == "completed", run
    assert json.loads((table / "table.json").read_text()).keys() == {"a", "b"}
    assert files_holding(data, _CREDENTIAL) == set()
    assert "runs" in files_holding(data, "tenant-of-the-output")
