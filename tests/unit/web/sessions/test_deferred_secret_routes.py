"""Runtime validation and YAML export return typed input refusals."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml
from pydantic import SecretBytes

from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import (
    _TEST_AUTHED_USER_ID,
    _lifespan_test_client,
    _save_composition_state_with_compose_authority,
)
from tests.unit.web._sync_asgi_client import SyncASGITestClient

_LEDGER = {"table": "_elspeth_effects", "schema_version": 1, "permissions": ["select", "insert"]}
_SCHEMA = {"mode": "fixed", "fields": ["text: str"]}


@pytest.fixture
def browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SyncASGITestClient]:
    from elspeth.web.app import create_app
    from elspeth.web.auth.middleware import get_current_user
    from elspeth.web.auth.models import UserIdentity
    from elspeth.web.config import WebSettings

    monkeypatch.delenv("DB_URL", raising=False)
    settings = WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_planner_max_request_bytes=1_000_000,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        plugin_allowlist=("sink:database", "sink:power_automate", "transform:field_mapper"),
        composer_boot_probe_enabled=False,
        power_automate_allowed_origins=("https://flow.example.invalid",),
        server_secret_allowlist=("DB_URL", "FLOW_URL", "UNWIRED_URL"),
        secret_wiring_allowlist=(
            {"secret": "DB_URL", "component_type": "sink", "plugin": "database", "option_key": "url"},
            {"secret": "FLOW_URL", "component_type": "sink", "plugin": "power_automate", "option_key": "auth.trigger_url_secret"},
        ),
    )
    app = create_app(settings=settings)
    wire_test_pipeline_user_authority(
        app, identity_id=_TEST_AUTHED_USER_ID, provider=settings.auth_provider, engine=app.state.session_engine
    )
    identity = UserIdentity(user_id=_TEST_AUTHED_USER_ID, username=_TEST_AUTHED_USER_ID)

    async def current_user() -> UserIdentity:
        return identity

    app.dependency_overrides[get_current_user] = current_user
    with (
        _lifespan_test_client(app) as raising,
        SyncASGITestClient(raising.app, raise_server_exceptions=False, transport_app=raising._app) as view,
    ):
        yield view


def _seed(client: Any, options: dict[str, Any], *, misplaced_aggregation: bool = False) -> tuple[UUID, UUID]:
    service = client.app.state.session_service
    settings = client.app.state.settings

    async def save() -> tuple[UUID, UUID]:
        record = await service.create_session(user_id=_TEST_AUTHED_USER_ID, title="validation", auth_provider_type=settings.auth_provider)
        source = await upload_source(client.app.state.session_engine, settings.data_dir, record.id, b"text\nhello\n")
        nodes: tuple[NodeSpec, ...] = ()
        if misplaced_aggregation:
            nodes = (
                NodeSpec(
                    id="summary_step",
                    node_type="aggregation",
                    plugin="field_mapper",
                    input="summary_in",
                    on_success="out",
                    on_error="discard",
                    options={"schema": {"mode": "observed"}},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            )
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="summary_in" if misplaced_aggregation else "out",
                options={"path": source.storage_path, "blob_ref": str(source.id), "schema": _SCHEMA},
                on_validation_failure="discard",
            ),
            nodes=nodes,
            edges=(),
            outputs=(OutputSpec(name="out", plugin="database", options=options, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        ).to_dict()
        saved = await _save_composition_state_with_compose_authority(
            service,
            record.id,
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
        return record.id, saved.id

    return asyncio.run(save())


@pytest.mark.parametrize(
    ("options", "valid"),
    [
        ({"url": "postgresql://app@db.example.invalid:5432/elspeth", "table": "records", "schema": _SCHEMA}, False),
        (
            {"url": "postgresql://app@db.example.invalid:5432/elspeth", "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
            True,
        ),
    ],
)
def test_validate_and_export_refuse_input_without_server_error(
    browser: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], valid: bool
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    monkeypatch.setenv("DB_URL", options["url"])
    session_id, state_id = _seed(browser, {**options, "url": {"secret_ref": "DB_URL"}})
    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": str(state_id)})
    assert validation.status_code == 200
    payload = validation.json()
    assert payload["is_valid"] is valid
    if not valid:
        assert any(error["error_code"] == "runtime_plugin_instantiation_failed" for error in payload["errors"])
    export = browser.get(f"/api/sessions/{session_id}/state/yaml")
    assert export.status_code == (200 if valid else 409)


def test_validate_refuses_an_unsupported_database_driver_and_export_keeps_only_the_secret_name(
    browser: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    monkeypatch.setenv("DB_URL", "foo://u@h/db")
    session_id, state_id = _seed(
        browser,
        {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
    )
    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": str(state_id)})
    assert validation.status_code == 200
    payload = validation.json()
    assert payload["is_valid"] is False
    assert payload["readiness"]["execution_ready"] is False
    assert any(
        (blocker["code"], blocker["component_type"], blocker["component_id"]) == ("plugin_instantiation", "sink", "database")
        for blocker in payload["readiness"]["blockers"]
    )
    assert any(
        error["component_type"] == "sink" and error["component_id"] == "database" and "unsupported_driver" in error["message"]
        for error in payload["errors"]
    )
    # The export knows the secret's name, never its value, so it can't judge the driver.
    export = browser.get(f"/api/sessions/{session_id}/state/yaml")
    assert export.status_code == 200
    assert "DB_URL" in export.text
    assert "foo://" not in export.text


def test_validate_misplaced_aggregation_returns_attributed_refusal(browser: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    monkeypatch.setenv("DB_URL", "postgresql://app@db.example.invalid:5432/elspeth")
    session_id, state_id = _seed(
        browser,
        {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
        misplaced_aggregation=True,
    )

    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": str(state_id)})

    assert validation.status_code == 200
    payload = validation.json()
    assert payload["is_valid"] is False
    assert any(
        error["error_code"] == "runtime_plugin_placement_invalid"
        and error["component_id"] == "summary_step"
        and error["component_type"] == "aggregation"
        for error in payload["errors"]
    )


def test_validate_resolved_database_port(
    browser: SyncASGITestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    monkeypatch.setenv("DB_URL", "postgresql://RoleQ729@HostQ729:PortQ729/StoreQ729")
    session_id, state_id = _seed(
        browser,
        {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
    )
    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": str(state_id)})
    assert validation.status_code == 200
    payload = validation.json()
    assert payload["is_valid"] is False
    assert payload["readiness"]["execution_ready"] is False
    assert any(
        (blocker["code"], blocker["component_type"], blocker["component_id"]) == ("plugin_instantiation", "sink", "database")
        for blocker in payload["readiness"]["blockers"]
    )
    assert any("bad_port" in error["message"] for error in payload["errors"])
    assert "Q729" not in validation.text
    assert "Q729" not in caplog.text


def test_export_with_wired_database_url_keeps_the_secret_reference(browser: SyncASGITestClient) -> None:
    session_id, _state_id = _seed(
        browser,
        {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
    )
    export = browser.get(f"/api/sessions/{session_id}/state/yaml")
    assert export.status_code == 200
    exported_yaml = export.json()["yaml"]
    document = yaml.safe_load(exported_yaml)
    assert document["sinks"]["out"]["options"]["url"] == {"secret_ref": "DB_URL"}
    assert "elspeth-preflight-secret-placeholder" not in export.text


_DATABASE_OPTIONS: dict[str, Any] = {"url": "${DB_URL}", "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER}
_FLOW_OPTIONS: dict[str, Any] = {
    "allowed_origin": "https://flow.example.invalid",
    "auth": {"method": "sas_url", "trigger_url_secret": "${FLOW_URL}"},
    "fields": ["text"],
    "schema": _SCHEMA,
}
_SECRET_VALUES = {
    "DB_URL": "postgresql://RoleQ731:PassQ731@HostQ731:5432/StoreQ731",  # secret-scan: allow-this-line
    "FLOW_URL": "https://flow.example.invalid/workflows/Q731/triggers/manual/paths/invoke?api-version=1&sig=SigQ731",
    "UNWIRED_URL": "postgresql://RoleQ731:PassQ731@HostQ731:5432/OtherQ731",  # secret-scan: allow-this-line
}


def _import_yaml(browser: SyncASGITestClient, plugin: str, options: dict[str, Any]) -> tuple[UUID, Any]:
    """Import a document through the real route, as a user pastes one."""
    session_id, _state_id = _seed(
        browser, {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER}
    )
    uploaded = browser.post(f"/api/sessions/{session_id}/blobs", files={"file": ("input.csv", io.BytesIO(b"text\nhello\n"), "text/csv")})
    assert uploaded.status_code == 201, uploaded.text
    document = {
        "sources": {
            "input": {
                "plugin": "csv",
                "on_success": "out",
                "options": {"schema": _SCHEMA, "on_validation_failure": "discard"},
            }
        },
        "sinks": {"out": {"plugin": plugin, "options": options, "on_write_failure": "discard"}},
    }
    return session_id, browser.post(
        f"/api/sessions/{session_id}/state/yaml", json={"yaml": json.dumps(document), "source_blob_ids": {"input": uploaded.json()["id"]}}
    )


@pytest.fixture
def secret_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    for name, value in _SECRET_VALUES.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("plugin", "options", "path", "held"),
    [
        ("database", _DATABASE_OPTIONS, ("url",), "${DB_URL}"),
        ("power_automate", _FLOW_OPTIONS, ("auth", "trigger_url_secret"), "${FLOW_URL}"),
    ],
)
def test_imported_exact_secret_name_validates_and_exports_unchanged(
    browser: SyncASGITestClient,
    secret_values: None,
    caplog: pytest.LogCaptureFixture,
    plugin: str,
    options: dict[str, Any],
    path: tuple[str, ...],
    held: str,
) -> None:
    """Export reads an exact ``${NAME}`` in a credential field as the secret it names, as validation does."""
    session_id, imported = _import_yaml(browser, plugin, options)
    assert imported.status_code == 200, imported.text
    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": imported.json()["id"]})
    assert validation.status_code == 200
    assert validation.json()["is_valid"] is True, validation.text

    export = browser.get(f"/api/sessions/{session_id}/state/yaml")

    assert export.status_code == 200, export.text
    value = yaml.safe_load(export.json()["yaml"])["sinks"]["out"]["options"]
    for key in path:
        value = value[key]
    assert value == held
    for response in (imported, validation, export):
        assert "Q731" not in response.text
        assert "elspeth-preflight-secret-placeholder" not in response.text
    assert "Q731" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "${NOT_A_SECRET}",
        "${DB_URL} ",
        "prefix-${DB_URL}",
        "${DB_URL:-not-a-url}",
        "${UNWIRED_URL}",
        "not-a-url",
    ],
    ids=["unknown_name", "trailing_text", "leading_text", "fallback_text", "not_wired_here", "literal"],
)
def test_export_still_refuses_an_invalid_database_url(
    browser: SyncASGITestClient, secret_values: None, caplog: pytest.LogCaptureFixture, url: str
) -> None:
    session_id, _state_id = _seed(browser, {**_DATABASE_OPTIONS, "url": url})
    export = browser.get(f"/api/sessions/{session_id}/state/yaml")
    assert export.status_code == 409, export.text
    assert "Q731" not in export.text
    assert "Q731" not in caplog.text


def test_malformed_literal_url_does_not_echo_dummy_password(browser: SyncASGITestClient, caplog: pytest.LogCaptureFixture) -> None:
    marker = "DUMMYPASSWORDMARKER"
    session_id, state_id = _seed(
        browser,
        {
            "url": f"not-a-url?postgresql://u:{marker}@h/db?x",  # secret-scan: allow-this-line
            "table": "records",
            "schema": _SCHEMA,
            "effect_ledger": _LEDGER,
        },
    )
    validation = browser.post(f"/api/sessions/{session_id}/validate", params={"state_id": str(state_id)})
    export = browser.get(f"/api/sessions/{session_id}/state/yaml")
    assert validation.status_code != 500
    assert export.status_code != 500
    assert marker not in validation.text
    assert marker not in export.text
    assert marker not in repr(validation.json())
    assert marker not in caplog.text
