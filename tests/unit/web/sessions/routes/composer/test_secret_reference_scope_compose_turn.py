"""A secret reference outside plugin options stays literal through an imported state and a composer turn.

The session imports pipeline YAML through ``POST /api/sessions/{id}/state/yaml``. The only wired secret use in
it is the operator profile's credential on an llm step, injected server-side. A gate condition is written as an
exact ``${NAME}`` of a server secret in the user's inventory: one admitted nowhere, or the profile's own
credential, which is admitted at exactly one position (the profile's) and so nowhere in a gate. One composer turn then runs through the
repository's job runner, with only the provider SDK call scripted.

The secret's value must reach none of: the provider requests, ``GET messages``, ``GET state`` or any column of
the session store. The condition is persisted as written (the positive control for the store scan), and the
profile's own credential is never written anywhere either.

In-process ASGI client; the secret service is the real ``ScopedSecretResolver`` around a specced
``WebSecretService`` whose inventory holds both names at server scope.
"""

from __future__ import annotations

import json
import secrets as pysecrets
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
import yaml
from sqlalchemy import MetaData, select
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.composer.test_compose_loop_llm_audit import _make_llm_response as audited_response
from tests.unit.web.sessions.routes.composer.test_yaml_import_nested_template import _profile_app
from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job

from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem
from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService

_GATE_SECRET = "GATE_SECRET"
_PROFILE_SECRET = "PROFILE_TEST_KEY"


def _secret_service(app: Any, values: dict[str, str]) -> ScopedSecretResolver:
    inner = create_autospec(WebSecretService, instance=True)
    inner.list_refs.side_effect = lambda user_id, **_kwargs: [
        SecretInventoryItem(name=name, scope="server", available=True, reason=None) for name in values
    ]
    inner.has_ref.side_effect = lambda user_id, name, **_kwargs: name in values
    inner.has_ref_scoped.side_effect = lambda user_id, name, scope, **_kwargs: name in values and scope == "server"

    def resolve(user_id: str, name: str, *_args: Any, **_kwargs: Any) -> ResolvedSecret | None:
        if name not in values:
            return None
        return ResolvedSecret(name=name, value=values[name], scope="server", fingerprint="b" * 64)

    inner.resolve.side_effect = resolve
    inner.resolve_scoped.side_effect = resolve
    return ScopedSecretResolver(
        inner,
        auth_provider_type=app.state.settings.auth_provider,
        secret_recorder_factory=recorded_scoped_secret_accesses,
    )


def _pipeline_yaml(condition: str) -> str:
    pipeline = {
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
            {"name": "split", "input": "scored", "condition": condition, "on_error": "discard", "routes": {"true": "a", "false": "b"}}
        ],
        "sinks": {
            name: {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": f"outputs/{name}.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
            }
            for name in ("a", "b")
        },
    }
    return yaml.safe_dump(pipeline, sort_keys=False)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", [_GATE_SECRET, _PROFILE_SECRET], ids=["unadmitted-name", "profile-credential-name"])
async def test_imported_gate_condition_secret_reference_is_never_resolved_into_a_turn(
    planted: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {_GATE_SECRET: f"gatevalue{pysecrets.token_hex(8)}", _PROFILE_SECRET: f"profilevalue{pysecrets.token_hex(8)}"}
    app, sessions = _profile_app(tmp_path)
    base = app.state.plugin_snapshot_factory.snapshot
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(
        PluginAvailabilitySnapshot.create(
            policy_hash=base.policy_hash,
            principal_scope=base.principal_scope,
            available=base.available,
            unavailable=base.unavailable,
            selected=base.selected,
            usable_profile_aliases=base.usable_profile_aliases,
            selected_profile_aliases=((PluginId("transform", "llm"), "text-model"),),
            binding_generation_fingerprint=base.binding_generation_fingerprint,
        )
    )
    app.state.scoped_secret_resolver = _secret_service(app, values)
    session = await sessions.create_session("alice", "secret reference scope", "local")
    client = SyncASGITestClient(app)
    condition = "${" + planted + "}"

    imported = client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _pipeline_yaml(condition)})
    assert imported.status_code == 200, imported.text

    provider_requests: list[str] = []

    async def provider(**kwargs: Any) -> Any:
        provider_requests.append(json.dumps(kwargs.get("messages"), default=str))
        if "response_format" in kwargs:
            verdict: dict[str, object] = {
                "verdict": "CLEAN",
                "category": "other",
                "steps": [],
                "findings": "",
                "note": None,
                "publication_verdict": "ADMIT",
            }
            return audited_response(content=json.dumps(verdict))
        return audited_response(content="The saved pipeline is unchanged.")

    monkeypatch.setattr("litellm.acompletion", provider)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kwargs: ComposerAvailability(available=True, provider="test", model=kwargs["model"]),
    )
    app.state.composer_service = ComposerServiceImpl(
        catalog=app.state.catalog_service,
        settings=app.state.settings,
        sessions_service=sessions,
        session_engine=app.state.session_engine,
        secret_service=app.state.scoped_secret_resolver,
        blob_service=None,
        plugin_snapshot_factory=app.state.plugin_snapshot_factory.for_user_id,
        operator_profile_registry=app.state.operator_profile_registry,
    )
    snapshot_factory = app.state.plugin_snapshot_factory
    async with _running_job(app, sessions, session.id, kind="compose_message", content="Check the saved pipeline.") as job:
        await _run(app, job)
    app.state.plugin_snapshot_factory = snapshot_factory

    assert provider_requests, "the turn reached the provider"
    messages = client.get(f"/api/sessions/{session.id}/messages")
    state = client.get(f"/api/sessions/{session.id}/state")
    assert messages.status_code == 200 and state.status_code == 200
    assert _store_cells_containing(app.state.session_engine, condition), "control: the store scan sees the condition as written"
    for name, value in values.items():
        assert not [index for index, request in enumerate(provider_requests) if value in request], name
        assert value not in messages.text, name
        assert value not in state.text, name
        assert _store_cells_containing(app.state.session_engine, value) == [], name
