"""An undeclared secret reference is refused at /validate and at /execute.

A source's ``field_mapping`` values become row keys and output column names,
and a csv sink's ``headers`` mapping values become the artifact's header row.
A server secret wired into either cannot be made credential-bearing by an exact
wiring rule: neither plugin declares these options as credentials. ``/execute``
without a prior ``/validate`` must refuse it before a run is created, so the
secret value never reaches output, the audit database or the payload store.

Driven through the real routes with the in-process ASGI client and a real app.
The wiring rule is added to the settings without validation, because
settings load refuses a rule on an emitted option; this isolates placement as
the control under test.
"""

from __future__ import annotations

import secrets as pysecrets
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

_SECRET = "EMITTED_PROBE_KEY"
_MARKER = {"secret_ref": _SECRET, "secret_scope": "server"}
_ENV_REF = "${" + _SECRET + "}"

# (source extra options, sink headers or None, component type, plugin, option_key of the wired site)
type _Case = tuple[dict[str, Any], dict[str, Any] | None, str, str, str]

_CASES: dict[str, _Case] = {
    "field-mapping-marker": ({"field_mapping": {"api_key": _MARKER}}, None, "source", "csv", "field_mapping.api_key"),
    "field-mapping-env-ref": ({"field_mapping": {"api_key": _ENV_REF}}, None, "source", "csv", "field_mapping.api_key"),
    "sink-headers-marker": ({}, {"id": "ID", "api_key": _MARKER, "name": "Name"}, "sink", "csv", "headers.api_key"),
}


def _grep(root: Path, needle: bytes) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and needle in path.read_bytes())


def _settings(work_dir: Path, *, component_type: str, plugin: str, option_key: str, plugin_allowlist: tuple[str, ...] = ()) -> Any:
    from elspeth.web.config import WebSettings
    from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings

    for name in ("runs", "outputs", "blobs"):
        (work_dir / name).mkdir(parents=True, exist_ok=True)
    payloads = work_dir / "payloads"
    payloads.mkdir(mode=0o700, exist_ok=True)
    rule = SecretWiringRuleSettings.model_construct(secret=_SECRET, component_type=component_type, plugin=plugin, option_key=option_key)
    settings = WebSettings(
        data_dir=work_dir,
        landscape_url=f"sqlite:///{work_dir}/runs/audit.db",
        payload_store_path=payloads,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        server_secret_allowlist=(_SECRET,),
        plugin_allowlist=plugin_allowlist,
    ).model_copy(update={"secret_wiring_allowlist": (rule,)})
    assert [(r.secret, r.component_type, r.plugin, r.option_key) for r in settings.secret_wiring_allowlist] == [
        (_SECRET, component_type, plugin, option_key)
    ], "the exact wiring rule did not reach the settings"
    return settings


async def _drive(
    case: str,
    spec: _Case,
    work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    validate_first: bool,
    output: tuple[str, dict[str, Any]] | None = None,
    plugin_allowlist: tuple[str, ...] = (),
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager

    from elspeth.web.app import create_app
    from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
    from elspeth.web.sessions.protocol import CompositionStateData

    source_extra, headers, component_type, plugin, option_key = spec
    canary = f"canary_{pysecrets.token_hex(12)}"
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", f"fp-{pysecrets.token_hex(16)}")
    monkeypatch.setenv(_SECRET, canary)

    app = create_app(
        settings=_settings(work_dir, component_type=component_type, plugin=plugin, option_key=option_key, plugin_allowlist=plugin_allowlist)
    )
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    observed: dict[str, Any] = {"canary": canary}

    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        assert login.status_code == 200, login.text
        auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=auth, json={"title": f"emitted option {case}"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]

        csv_in = await upload_source(app.state.session_engine, work_dir, session_id, b"id,api_key,name\n1,rowval1,alpha\n2,rowval2,beta\n")
        sink_options: dict[str, Any] = {"path": str(work_dir / "outputs" / session_id / "result.csv"), "schema": {"mode": "observed"}}
        if headers is not None:
            sink_options["headers"] = headers
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="primary",
                options={"path": csv_in.storage_path, "blob_ref": str(csv_in.id), "schema": {"mode": "observed"}, **source_extra},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="primary",
                    plugin="csv" if output is None else output[0],
                    options=sink_options if output is None else output[1],
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="emitted option", description="one csv source to one csv sink"),
            version=1,
        ).to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(session_id),
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=state["edges"],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )

        if validate_first:
            response = await client.post(f"/api/sessions/{session_id}/validate", headers=auth)
            assert response.status_code == 200, response.text
            body = response.json()
            observed["validate_is_valid"] = body["is_valid"]
            observed["validate_error_codes"] = sorted({error["error_code"] for error in body["errors"]})
            observed["validate_messages"] = [error["message"] for error in body["errors"]]
            observed["canary_in_response"] = canary in response.text
        else:
            response = await client.post(f"/api/sessions/{session_id}/execute", headers=auth)
            observed["execute_status"] = response.status_code
            detail = response.json()["detail"] if response.status_code != 202 else None
            errors = detail["errors"] if type(detail) is dict and "errors" in detail else []
            observed["execute_error_codes"] = sorted({error["error_code"] for error in errors})
            observed["canary_in_response"] = canary in response.text
        observed["output_files"] = sorted(str(path.relative_to(work_dir)) for path in (work_dir / "outputs").rglob("*") if path.is_file())

    observed["canary_files"] = _grep(work_dir, canary.encode())
    return observed


def _assert_grep_instrument_works(tmp_path: Path) -> None:
    control = tmp_path / "grep-control"
    control.mkdir()
    (control / "known.bin").write_bytes(b"xx canary_known yy")
    assert _grep(control, b"canary_known") == ["known.bin"]
    assert _grep(control, b"canary_absent") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_CASES))
async def test_validate_refuses_secret_inside_emitted_option_under_exact_rule(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _drive(case, _CASES[case], tmp_path / "work", monkeypatch, validate_first=True)

    assert observed["validate_is_valid"] is False, observed
    assert observed["validate_error_codes"] == ["disallowed_secret_ref"], observed
    assert any("only credential-bearing fields" in message for message in observed["validate_messages"]), observed
    assert any("none declared" in message for message in observed["validate_messages"]), observed
    assert observed["canary_in_response"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_CASES))
async def test_execute_without_validate_refuses_before_any_run(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_grep_instrument_works(tmp_path)

    observed = await _drive(case, _CASES[case], tmp_path / "work", monkeypatch, validate_first=False)

    assert observed["execute_status"] == 422, observed
    assert "disallowed_secret_ref" in observed["execute_error_codes"], observed
    assert observed["output_files"] == [], observed
    assert observed["canary_files"] == [], observed
    assert observed["canary_in_response"] is False


def _dataverse_output(column: object) -> tuple[str, dict[str, Any]]:
    """A Dataverse sink that maps the ``api_key`` field to the column named by ``column``."""
    return (
        "dataverse",
        {
            "environment_url": "https://tenant.crm.dynamics.com",
            "auth": {"method": "managed_identity"},
            "entity": "accounts",
            "schema": {"mode": "observed"},
            "field_mapping": {"name": "name", "api_key": column},
            "alternate_key": "accountnumber",
        },
    )


@pytest.mark.asyncio
async def test_validate_refuses_secret_in_a_dataverse_column_name_under_exact_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Dataverse sink's field_mapping values are column names in the target table."""
    spec: _Case = ({}, None, "sink", "dataverse", "field_mapping.api_key")
    observed = await _drive(
        "dataverse-field-mapping-marker",
        spec,
        tmp_path / "work",
        monkeypatch,
        validate_first=True,
        output=_dataverse_output(_MARKER),
        plugin_allowlist=("sink:dataverse",),
    )

    assert observed["validate_is_valid"] is False, observed
    assert observed["validate_error_codes"] == ["disallowed_secret_ref"], observed
    assert any("only credential-bearing fields" in message for message in observed["validate_messages"]), observed
    assert any("auth.client_secret" in message for message in observed["validate_messages"]), observed
    assert observed["canary_in_response"] is False


@pytest.mark.asyncio
async def test_control_literal_field_mapping_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the same pipeline with a literal mapping value is valid, so the refusal above is placement's."""
    control: _Case = ({"field_mapping": {"name": "renamed_column"}}, None, "source", "csv", "api_key")
    observed = await _drive("literal-control", control, tmp_path / "work", monkeypatch, validate_first=True)

    assert observed["validate_is_valid"] is True, observed
