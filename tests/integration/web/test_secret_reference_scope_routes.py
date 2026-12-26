"""A secret reference outside plugin options is never resolved by /validate or /execute.

Real app (real secret service; server values come from the process environment and the server allowlist),
a local user logged in through the auth route, and pipeline YAML imported through the state route. The
pipeline's only wired secret use is the operator profile's credential on an llm step, injected
server-side. The user approves their own prompt card through the same session-service methods the
interpretation resolve route calls, so validation runs past the review check.

An exact ``${NAME}`` of an allowlisted server secret is then written at one position outside plugin options:
either a name admitted nowhere, or the profile's own credential, which is admitted only at the profile's
position.
Its value must appear in neither response, nor in the session store, nor in any file under the data
directory. The control is the same pipeline with no reference: it validates, which shows that the
other cases reach the settings and graph checks.
"""

from __future__ import annotations

import secrets as pysecrets
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import MetaData, select

from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

_SECRET = "GATE_SECRET"
_PROFILE_SECRET = "PROFILE_TEST_KEY"
_REF = "${" + _SECRET + "}"
_VALID_CONDITION = "row['text'] == 'alpha'"

# test id -> the position outside plugin options that holds the reference
_POSITIONS: dict[str, str] = {
    "gate-condition": "condition",
    "gate-route-target": "routes",
    "source-on-success": "on_success",
    "sink-on-write-failure": "on_write_failure",
}


def _settings(work_dir: Path) -> Any:
    from elspeth.web.config import WebSettings

    for name in ("runs", "outputs", "blobs"):
        (work_dir / name).mkdir(parents=True, exist_ok=True)
    payloads = work_dir / "payloads"
    payloads.mkdir(mode=0o700, exist_ok=True)
    return WebSettings.model_validate(
        {
            "data_dir": work_dir,
            "landscape_url": f"sqlite:///{work_dir}/runs/audit.db",
            "payload_store_path": payloads,
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_boot_probe_enabled": False,
            "composer_rate_limit_per_minute": 10,
            "shareable_link_signing_key": b"\x00" * 32,
            "server_secret_allowlist": (_SECRET, _PROFILE_SECRET),
            "llm_profiles": {
                "text-model": {
                    "provider": "openrouter",
                    "model": "openai/gpt-5-mini",
                    "credential_scope": "server",
                    "credential_ref": _PROFILE_SECRET,
                }
            },
            "default_llm_profile": "text-model",
        }
    )


def _pipeline_yaml(position: str | None, out_dir: str, reference: str = _REF) -> str:
    pipeline: dict[str, Any] = {
        "sources": {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"schema": {"mode": "flexible", "fields": ["text: str"]}},
                "on_validation_failure": "discard",
            }
        },
        "transforms": [
            {
                "name": "classify",
                "plugin": "llm",
                "input": "rows",
                "on_success": "scored",
                "on_error": "discard",
                "options": {
                    "profile": "text-model",
                    "system_prompt": "You rate short texts.",
                    "required_input_fields": [],
                    "schema": {"mode": "observed"},
                    "queries": {
                        "q1": {
                            "input_fields": {"c": "text"},
                            "output_fields": [{"suffix": "score", "type": "integer"}],
                            "template": "Rate {{ row.c }}.",
                        }
                    },
                },
            }
        ],
        "gates": [
            {
                "name": "split",
                "input": "scored",
                "condition": _VALID_CONDITION,
                "on_error": "discard",
                "routes": {"true": "a", "false": "b"},
            }
        ],
        "sinks": {
            name: {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": f"{out_dir}/{name}.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
            }
            for name in ("a", "b")
        },
    }
    if position == "condition":
        pipeline["gates"][0]["condition"] = reference
    elif position == "routes":
        pipeline["gates"][0]["routes"]["true"] = reference
    elif position == "on_success":
        pipeline["sources"]["source"]["on_success"] = reference
    elif position == "on_write_failure":
        pipeline["sinks"]["a"]["on_write_failure"] = reference
    elif position is not None:
        raise AssertionError(position)
    return yaml.safe_dump(pipeline, sort_keys=False)


async def _approve_own_prompt_cards(app: Any, session_id: UUID) -> list[str]:
    from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
    from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
    from elspeth.web.sessions.converters import state_from_record
    from tests.helpers.prompt_review import reviewed_anchor_kwargs
    from tests.helpers.session_fences import fenced_operation_context

    service = app.state.session_service
    approved: list[str] = []
    for _ in range(10):
        current = await service.get_current_state(session_id)
        node = next(node for node in state_from_record(current).nodes if node.id == "classify")
        rows = node.options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in node.options else []
        pending = [row for row in rows if row["status"] == "pending"]
        if not pending:
            return approved
        row = pending[0]
        kind = InterpretationKind(row["kind"])
        with fenced_operation_context(app.state.session_engine, session_id) as operation:
            event = (
                await service.create_pending_interpretation_event(
                    session_id=session_id,
                    composition_state_id=current.id,
                    affected_node_id="classify",
                    tool_call_id="secret-reference-scope",
                    user_term=row["user_term"],
                    kind=kind,
                    llm_draft=row["draft"],
                    model_identifier="test-model",
                    model_version="1",
                    provider="test-provider",
                    composer_skill_hash="a" * 64,
                    session_operation_context=operation,
                )
            ).event
            await service.resolve_interpretation_event(
                session_id=session_id,
                event_id=event.id,
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                amended_value=None,
                actor="user:alice",
                session_operation_context=operation,
                **await reviewed_anchor_kwargs(service, session_id, event.id, kind),
            )
        approved.append(row["kind"])
    raise AssertionError("prompt cards did not settle")


async def _point_source_at(app: Any, session_id: UUID, csv_path: str) -> None:
    """Re-save the current state with the source reading the user's own file, as an uploaded file would."""
    from elspeth.contracts.freeze import deep_thaw
    from elspeth.web.sessions.protocol import CompositionStateData

    service = app.state.session_service
    current = await service.get_current_state(session_id)
    sources = deep_thaw(current.sources)
    sources["source"]["options"]["path"] = csv_path
    await _save_composition_state_with_compose_authority(
        service,
        session_id,
        CompositionStateData(
            sources=sources,
            nodes=deep_thaw(current.nodes),
            edges=deep_thaw(current.edges or []),
            outputs=deep_thaw(current.outputs),
            metadata_=deep_thaw(current.metadata_) if current.metadata_ is not None else None,
            is_valid=current.is_valid,
            validation_errors=None,
        ),
        provenance="session_seed",
    )


def _files_containing(root: Path, needle: bytes) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and needle in path.read_bytes())


def _store_cells_containing(engine: Any, needle: str) -> list[tuple[str, str]]:
    metadata = MetaData()
    metadata.reflect(bind=engine)
    found: list[tuple[str, str]] = []
    with engine.connect() as connection:
        for table in metadata.tables.values():
            for row in connection.execute(select(table)).mappings():
                for column, cell in row.items():
                    if cell is not None and needle in str(cell):
                        found.append((table.name, column))
    return found


async def _skip_catalog_prime(_settings: Any) -> None:
    """Keep the app's boot off the network; the bundled model catalog stays in use."""


async def _drive(
    position: str | None, work_dir: Path, monkeypatch: pytest.MonkeyPatch, *, execute: bool, planted: str = _SECRET
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager

    import elspeth.web.app as web_app

    monkeypatch.setattr(web_app, "_boot_prime_openrouter_catalog", _skip_catalog_prime)
    values = {_SECRET: f"gatevalue{pysecrets.token_hex(8)}", _PROFILE_SECRET: f"profilevalue{pysecrets.token_hex(8)}"}
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", f"fp-{pysecrets.token_hex(16)}")
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    app = web_app.create_app(settings=_settings(work_dir))
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    observed: dict[str, Any] = {"values": values}
    async with (
        # Bounds a hang only: startup writes several databases, which a busy disk makes slow.
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        assert login.status_code == 200, login.text
        auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=auth, json={"title": "secret reference scope"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        csv_in = work_dir / "blobs" / session_id / "input.csv"
        csv_in.parent.mkdir(parents=True, exist_ok=True)
        csv_in.write_text("text\nalpha\nbeta\n", encoding="utf-8")
        imported = await client.post(
            f"/api/sessions/{session_id}/state/yaml",
            headers=auth,
            json={"yaml": _pipeline_yaml(position, str(work_dir / "outputs" / session_id), "${" + planted + "}")},
        )
        assert imported.status_code == 200, imported.text
        assert await _approve_own_prompt_cards(app, UUID(session_id)), "the user approved their own prompt card"
        await _point_source_at(app, UUID(session_id), str(csv_in))
        validated = await client.post(f"/api/sessions/{session_id}/validate", headers=auth)
        assert validated.status_code == 200, validated.text
        observed["validate"] = validated.json()
        observed["texts"] = [validated.text]
        if execute:
            executed = await client.post(f"/api/sessions/{session_id}/execute", headers=auth)
            observed["execute_status"] = executed.status_code
            observed["texts"].append(executed.text)
        observed["store_has_reference"] = bool(_store_cells_containing(app.state.session_engine, "${" + planted + "}"))
        observed["store"] = {name: _store_cells_containing(app.state.session_engine, value) for name, value in values.items()}
    observed["files"] = {name: _files_containing(work_dir, value.encode()) for name, value in values.items()}
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", [_SECRET, _PROFILE_SECRET], ids=["unadmitted-name", "profile-credential-name"])
@pytest.mark.parametrize("position", sorted(_POSITIONS))
async def test_secret_reference_outside_options_is_never_resolved_by_validate_or_execute(
    position: str, planted: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _drive(_POSITIONS[position], tmp_path / "work", monkeypatch, execute=True, planted=planted)

    assert observed["validate"]["is_valid"] is False, observed["validate"]
    assert observed["execute_status"] == 422
    assert observed["store_has_reference"], "control: the store scan sees the reference as written"
    for name, value in observed["values"].items():
        assert not [text for text in observed["texts"] if value in text], name
        assert observed["store"][name] == [], name
        assert observed["files"][name] == [], name


@pytest.mark.asyncio
async def test_control_the_same_pipeline_without_a_reference_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observed = await _drive(None, tmp_path / "work", monkeypatch, execute=False)

    assert observed["validate"]["is_valid"] is True, observed["validate"]
