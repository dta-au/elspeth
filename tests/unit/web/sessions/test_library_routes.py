"""The library HTTP surface over real session and library authorities."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import pytest
import yaml
from httpx import AsyncClient, Response
from sqlalchemy import func, insert, null, select, update

from elspeth.contracts.auth import IdentityProviderType
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.secrets import WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer import source_demand
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.coordination.identity_authority import RepositoryIdentityAuthority
from elspeth.web.coordination.library_authority import LibraryForkSource, RepositoryLibraryAuthority
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationRecordDamagedError
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material_in_state
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    RAW_HTML_CLEANUP_USER_TERM,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.models import (
    composition_states_table,
    identities_table,
    identity_roles_table,
    library_entries_table,
    sessions_table,
)
from elspeth.web.sessions.protocol import CompositionStateData, SessionNotFoundError, SessionRecord
from elspeth.web.sessions.routes.composer.state import ImportStateYamlRequest, seed_state_from_runtime_yaml
from elspeth.web.sessions.routes.workflow import library as library_routes
from elspeth.web.sessions.routes.workflow.library import create_library_router
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.library_sessions import LIBRARY_INPUT, seed_library_session
from tests.helpers.worker_probe import WorkerProbe, answer_during_probe
from tests.integration.web.conftest import _save_composition_state_with_compose_authority, _seed_session_with_state
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.composer.test_explicit_failure_choices import _ordinary_failure_yaml
from tests.unit.web.coordination.test_ended_run_leases import damage_the_record
from tests.unit.web.sessions.routes.composer.test_protection_route_import import _runtime_yaml


@dataclass
class _Actor:
    identity_id: str = "alice"


@pytest.fixture
def library_client(closed_local_app: SyncASGITestClient, tmp_path: Path) -> tuple[SyncASGITestClient, _Actor, list[str]]:
    client = closed_local_app
    client.app.state.settings = client.app.state.settings.model_copy(
        update={"deployment_aws_region": "ap-southeast-2", "aws_s3_source_profiles": (LIBRARY_INPUT,)}
    )
    actor = _Actor()
    events: list[str] = []
    audit_calls: list[dict[str, object]] = []

    async def current_user() -> UserIdentity:
        return UserIdentity(user_id=actor.identity_id, username=actor.identity_id)

    def record_published(_request: object, **fields: object) -> None:
        events.append("published")
        audit_calls.append(fields)

    def record_curated(_request: object, **fields: object) -> None:
        events.append(str(fields["action"]))
        audit_calls.append(fields)

    client.app.dependency_overrides[get_current_user] = current_user
    client.app.state.library_audit_calls = audit_calls
    client.app.state.auth_audit_recorder = SimpleNamespace(
        record_library_published=record_published,
        record_library_accepted=lambda request, **fields: record_curated(request, action="accepted", **fields),
        record_library_rejected=lambda request, **fields: record_curated(request, action="rejected", **fields),
        record_library_deprecated=lambda request, **fields: record_curated(request, action="deprecated", **fields),
        record_library_recalled=lambda request, **fields: record_curated(request, action="recalled", **fields),
    )
    engine = client.app.state.session_engine
    with engine.begin() as conn:
        for identity_id in ("alice", "bob", "carol"):
            ensure_test_identity(conn, identity_id=identity_id)
        for identity_id in ("bob",):
            conn.execute(
                insert(identity_roles_table).values(
                    role_id=str(uuid4()),
                    identity_id=identity_id,
                    role="user",
                    expires_at=None,
                    note="fixture",
                    scope=None,
                    granted_by_identity_id=identity_id,
                    granted_at=datetime.now(UTC),
                    revoked_at=None,
                )
            )
        conn.execute(
            insert(identity_roles_table).values(
                role_id=str(uuid4()),
                identity_id="carol",
                role="curator",
                expires_at=None,
                note="fixture",
                scope=None,
                granted_by_identity_id="carol",
                granted_at=datetime.now(UTC),
                revoked_at=None,
            )
        )
    client.app.state.identity_authority = RepositoryIdentityAuthority(engine, lifecycle_effect=lambda _token, _event: None)
    parent_store = FilesystemPayloadStore(tmp_path / "payloads")
    client.app.state.library_authority = RepositoryLibraryAuthority(
        engine, payload_store=FilesystemPayloadStore(parent_store.base_path / "library")
    )
    client.app.include_router(create_library_router())
    return client, actor, events


def _publish(client: SyncASGITestClient, *, owner: str = "alice") -> tuple[UUID, dict[str, object]]:
    session_id = seed_library_session(client, user_id=owner)
    published = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "shared pipeline"})
    assert published.status_code == 201, published.text
    return session_id, published.json()


def _persist_state(client: SyncASGITestClient, session_id: UUID, state: Any) -> Any:
    written = state.to_dict()
    return asyncio.run(
        _save_composition_state_with_compose_authority(
            client.app.state.session_service,
            session_id,
            CompositionStateData(
                sources=written["sources"],
                nodes=written["nodes"],
                edges=written["edges"],
                outputs=written["outputs"],
                metadata_=written["metadata"],
                is_valid=False,
            ),
            provenance="tool_call",
        )
    )


def test_library_owner_is_told_to_bind_a_long_export_before_publication(library_client):
    """Without the owner check the first refusal would arrive at the recipient's fork."""
    from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state

    client, _, _ = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    state = _amended_approved_state(amendments={"category": "many words " * 60, "audience": "new users"})
    _persist_state(client, session_id, state)
    response = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "shared pipeline"})
    assert response.status_code == 400, response.text
    assert all(word in response.json()["detail"] for word in ("code_themes", "prompt_template", "UTF-8 text file", "bind"))


def _pending_requirement(kind: InterpretationKind, *, component_id: str) -> dict[str, object]:
    if kind is InterpretationKind.VAGUE_TERM:
        user_term = "ambiguous"
    elif kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        user_term = f"llm_prompt_template:{component_id}"
    elif kind is InterpretationKind.LLM_MODEL_CHOICE:
        user_term = f"llm_model_choice:{component_id}"
    elif kind is InterpretationKind.PIPELINE_DECISION:
        user_term = RAW_HTML_CLEANUP_USER_TERM
    elif kind is InterpretationKind.INVENTED_SOURCE:
        user_term = "inline_source_url_list"
    else:
        raise AssertionError(f"{kind.value} is derived from source demand, not a staged fixture row")
    return {
        "id": f"review-{kind.value}",
        "kind": kind.value,
        "user_term": user_term,
        "status": "pending",
        "draft": f"Answer for {kind.value}",
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }


def _state_with_pending_kind(client: SyncASGITestClient, session_id: UUID, kind: InterpretationKind) -> Any:
    record = asyncio.run(client.app.state.session_service.get_current_state(session_id))
    assert record is not None
    state = state_from_committed_record(record)
    [node] = state.nodes
    if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
        demanded = replace(node, plugin="llm", options={"required_input_fields": ["colour"]})
        return replace(state, nodes=(demanded,))
    if kind is InterpretationKind.INVENTED_SOURCE:
        [(source_name, source)] = state.sources.items()
        source_options = {
            **source.options,
            SOURCE_AUTHORING_KEY: {
                "modality": CreationModality.LLM_GENERATED.value,
                "content_hash": "a" * 64,
                "review_event_id": None,
                "resolved_kind": None,
            },
            INTERPRETATION_REQUIREMENTS_KEY: [_pending_requirement(kind, component_id=SOURCE_COMPONENT_ID)],
        }
        return replace(state, sources={source_name: replace(source, options=source_options)})
    plugin = (
        "llm"
        if kind
        in {
            InterpretationKind.VAGUE_TERM,
            InterpretationKind.LLM_PROMPT_TEMPLATE,
            InterpretationKind.LLM_MODEL_CHOICE,
        }
        else node.plugin
    )
    options = {INTERPRETATION_REQUIREMENTS_KEY: [_pending_requirement(kind, component_id=node.id)]}
    return replace(state, nodes=(replace(node, plugin=plugin, options=options),))


def _open_invented_source_review(client: SyncASGITestClient, session_id: UUID) -> Any:
    record = asyncio.run(client.app.state.session_service.get_current_state(session_id))
    assert record is not None
    state = state_from_committed_record(record)
    [(source_name, source)] = state.sources.items()
    draft = "https://example.gov.au/data.csv"
    source_options = {
        **source.options,
        SOURCE_AUTHORING_KEY: {
            "modality": CreationModality.LLM_GENERATED.value,
            "content_hash": "a" * 64,
            "review_event_id": None,
            "resolved_kind": None,
        },
        INTERPRETATION_REQUIREMENTS_KEY: [
            {**_pending_requirement(InterpretationKind.INVENTED_SOURCE, component_id=SOURCE_COMPONENT_ID), "draft": draft}
        ],
    }
    anchor = _persist_state(client, session_id, replace(state, sources={source_name: replace(source, options=source_options)}))
    service = client.app.state.session_service

    async def create() -> Any:
        lease = await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        async with lease:
            result = await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=anchor.id,
                affected_node_id=SOURCE_COMPONENT_ID,
                tool_call_id="call-library-publication-review",
                user_term="inline_source_url_list",
                kind=InterpretationKind.INVENTED_SOURCE,
                llm_draft=draft,
                model_identifier="anthropic/test-model",
                model_version="1",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                session_operation_context=lease.context,
            )
        return result.event

    return asyncio.run(create())


def _resolve_review(client: SyncASGITestClient, session_id: UUID, event_id: object) -> None:
    response = client.post(
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 200, response.text


def test_fork_parent_only_payload_returns_clear_unavailable_conflict(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
    tmp_path: Path,
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    accepted = client.post(f"/api/library/{published['entry_id']}/accept", json={})
    assert accepted.status_code == 200, accepted.text
    authority = client.app.state.library_authority
    digest = published["payload_digest"]
    parent = FilesystemPayloadStore(tmp_path / "payloads")
    assert parent.store(authority._payload_store.retrieve(digest)) == digest
    assert isinstance(authority._payload_store, FilesystemPayloadStore)
    authority._payload_store._path_for_hash(digest).unlink()
    actor.identity_id = "bob"
    response = SyncASGITestClient(client.app, raise_server_exceptions=False).post(f"/api/library/{published['entry_id']}/fork")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error_type"] == "library_payload_unavailable"
    assert "republish" in response.json()["detail"]["detail"]


def test_publish_curate_and_browse_hides_source_session(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, actor, events = library_client
    session_id, published = _publish(client)
    assert (published["state"], published["version"], published["compartment_id"]) == ("pending", 1, "test-compartment")
    assert published["published_from_session_id"] == str(session_id)

    actor.identity_id = "bob"
    assert client.get("/api/library").json()["entries"] == []
    assert client.get(f"/api/sessions/{session_id}").status_code == 404
    assert client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "stolen"}).status_code == 404
    assert client.get("/api/library", params={"view": "queue"}).status_code == 404
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 404

    actor.identity_id = "carol"
    queue = client.get("/api/library", params={"view": "queue"})
    assert [entry["entry_id"] for entry in queue.json()["entries"]] == [published["entry_id"]]
    accepted = client.post(f"/api/library/{published['entry_id']}/accept", json={"note": "reviewed"})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["state"] == "accepted"

    actor.identity_id = "bob"
    browse = client.get("/api/library").json()["entries"]
    assert [entry["entry_id"] for entry in browse] == [published["entry_id"]]
    assert browse[0]["published_from_session_id"] is None
    assert browse[0]["payload_digest"] == published["payload_digest"]
    assert events == ["published", "accepted"]
    assert [call["entry_compartment_id"] for call in client.app.state.library_audit_calls] == ["test-compartment"] * 2


def _assert_nothing_published(client: SyncASGITestClient, events: list[str]) -> None:
    assert events == []
    assert not any(client.app.state.library_authority._payload_store.base_path.iterdir())
    with client.app.state.session_engine.connect() as conn:
        assert conn.execute(select(library_entries_table)).first() is None


def test_publish_refuses_a_session_upload_before_writing(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, _, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    response = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Ratings"})
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error_type"] == "library_entry_needs_profile_bound_source"
    assert detail["sources"] == ["source"]
    assert "publish a profile-bound source instead" in detail["detail"]
    _assert_nothing_published(client, events)


def _assert_upload_refused(
    client: SyncASGITestClient,
    events: list[str],
    session_id: UUID,
    description: str,
    options: dict[str, list[str]],
    *,
    inject: bool = False,
) -> None:
    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Ratings"})
    assert refused.status_code == 409, refused.text
    advice = (
        "Remove the file_inject step, then publish again."
        if inject
        else "Write the content into the pipeline itself or remove the option or step, then publish again."
    )
    assert refused.json()["detail"] == {
        "error_type": "library_entry_needs_inline_text",
        "detail": f"Library entries cannot include uploaded files. {description}. {advice}",
        "options": options,
    }
    _assert_nothing_published(client, events)


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("prompt_template", "The prompt"),
        ("system_prompt", "The system prompt"),
        ("queries.q2.template", "The prompt for query 'q2'"),
        ("queries[1].template", "The prompt for query 2"),
        ("lookup.guide", "Lookup 'guide'"),
    ],
)
def test_publish_requires_inline_step_text(library_client: tuple[SyncASGITestClient, _Actor, list[str]], path: str, label: str) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    state = state_from_committed_record(asyncio.run(client.app.state.session_service.get_current_state(session_id)))
    url = f"/api/sessions/{session_id}/library/publish"

    def save(value: object) -> None:
        options: dict[str, Any] = {"prompt_template": "Rate {{ row.review }}", "system_prompt": "Rate reviews."}
        if path == "queries[1].template":
            options["queries"] = [{"name": "q1", "template": "First"}, {"name": "q2", "template": value}]
        else:
            target = options
            *parents, key = path.split(".")
            for parent in parents:
                target[parent] = {}
                target = target[parent]
            target[key] = value
        if isinstance(options["prompt_template"], str):
            review = _pending_requirement(InterpretationKind.LLM_PROMPT_TEMPLATE, component_id="rate")
            review.update(
                status="resolved",
                event_id=str(uuid4()),
                accepted_value=review["draft"],
                resolved_prompt_template_hash=prompt_review_anchor_hash_from_options(options),
            )
            options[INTERPRETATION_REQUIREMENTS_KEY] = [review]
        node = replace(state.nodes[0], id="rate", plugin="llm", options=options)
        _persist_state(client, session_id, replace(state, nodes=(node,)))

    save({"blob_ref": str(uuid4()), "mode": "inline_content", "sha256": "ab" * 32, "encoding": "utf-8"})
    _assert_upload_refused(client, events, session_id, f"{label} in step 'rate' uses one", {"step:rate": [path]})

    save("Give a score for {{ row.review }}")
    published = client.post(url, json={"title": "Ratings"})
    assert published.status_code == 201, published.text
    inline = state_from_committed_record(asyncio.run(client.app.state.session_service.get_current_state(session_id)))
    payload = client.app.state.library_authority._payload_store.retrieve(published.json()["payload_digest"])
    assert payload == generate_public_yaml(inline).encode()
    assert b"Give a score for {{ row.review }}" in payload
    assert events == ["published"]


_UPLOAD = {"blob_ref": str(uuid4()), "mode": "inline_content", "sha256": "ab" * 32}


@pytest.mark.parametrize(
    ("plugin", "options", "path", "label"),
    [
        ("llm", {"lookup": _UPLOAD}, "lookup", "The lookup table"),
        ("llm", {"lookup": {"blob_id": _UPLOAD}}, "lookup.blob_id", "Lookup 'blob_id'"),
        ("llm", {"lookup": {"source_authoring": {"guide": _UPLOAD}}}, "lookup.source_authoring.guide", "Lookup 'source_authoring.guide'"),
        ("file_inject", {"files": {"guide": {"content": _UPLOAD}}}, "files.guide.content", "The content of file 'guide'"),
    ],
)
def test_publish_names_uploaded_step_options(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], plugin: str, options: dict[str, Any], path: str, label: str
) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    state = state_from_committed_record(asyncio.run(client.app.state.session_service.get_current_state(session_id)))
    node = replace(state.nodes[0], id="rate", plugin=plugin, options=options)
    _persist_state(client, session_id, replace(state, nodes=(node,)))
    _assert_upload_refused(
        client, events, session_id, f"{label} in step 'rate' uses one", {"step:rate": [path]}, inject=plugin == "file_inject"
    )


@pytest.mark.parametrize(
    ("source_plugin", "output_file", "description"),
    [
        ("llm", False, "The system prompt in source 'source' uses one"),
        ("csv", False, "Option 'delimiter' in source 'source' uses one"),
        (None, True, "Option 'delimiter' in output 'out' uses one"),
        ("csv", True, "Option 'delimiter' in source 'source' and option 'delimiter' in output 'out' use one"),
    ],
)
def test_publish_names_uploaded_source_and_output_options(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], source_plugin: str | None, output_file: bool, description: str
) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    state = state_from_committed_record(asyncio.run(client.app.state.session_service.get_current_state(session_id)))
    if source_plugin:
        source = state.sources["source"]
        options = {"schema": source.options["schema"], "delimiter": _UPLOAD}
        if source_plugin == "llm":
            options = {"profile": "text-model", "prompt_template": "Supply a review.", "system_prompt": _UPLOAD, "response_field": "review"}
        state = replace(state, sources={"source": replace(source, plugin=source_plugin, options=options)})
    if output_file:
        output = state.outputs[0]
        state = replace(state, outputs=(replace(output, options={**output.options, "delimiter": _UPLOAD}),))
    _persist_state(client, session_id, state)
    expected = {"source:source": ["system_prompt" if source_plugin == "llm" else "delimiter"]} if source_plugin else {}
    if output_file:
        expected["output:out"] = ["delimiter"]
    _assert_upload_refused(client, events, session_id, description, expected)


@pytest.mark.parametrize("field", ["blob_ref", "blob_id"])
def test_publish_names_a_reserved_field_without_claiming_an_upload(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], field: str
) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    state = state_from_committed_record(asyncio.run(client.app.state.session_service.get_current_state(session_id)))
    node = replace(state.nodes[0], id="rate", plugin="field_mapper", options={"mapping": {field: "document"}})
    _persist_state(client, session_id, replace(state, nodes=(node,)))
    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Ratings"})
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]["detail"]
    assert "step:rate.options.mapping" in detail and "uploaded" not in detail
    _assert_nothing_published(client, events)


def test_publish_review_drift_refuses_without_writing(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    state = _state_with_pending_kind(client, session_id, InterpretationKind.LLM_PROMPT_TEMPLATE)
    [node] = state.nodes
    [requirement] = node.options[INTERPRETATION_REQUIREMENTS_KEY]
    # The saved answer lacks the hash that binds it to the prompt.
    resolved = {**requirement, "status": "resolved", "event_id": str(uuid4()), "accepted_value": requirement["draft"]}
    options = {"prompt_template": requirement["draft"], INTERPRETATION_REQUIREMENTS_KEY: [resolved]}
    _persist_state(client, session_id, replace(state, nodes=(replace(node, options=options),)))

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Reviewed prompt"})

    assert refused.status_code == 409, refused.text
    message = "The approved llm_prompt_template review for transform 'pass' no longer matches the current pipeline. Nothing was published."
    assert refused.json()["detail"] == {
        "error_type": "interpretation_review_drift",
        "detail": message,
        "component_id": "pass",
        "component_type": "transform",
        "review_kind": "llm_prompt_template",
    }
    _assert_nothing_published(client, events)


def test_publish_review_capacity_refuses_without_writing(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    state = _state_with_pending_kind(client, session_id, InterpretationKind.SOURCE_DATA_CONTRACT)
    _persist_state(client, session_id, state)
    monkeypatch.setattr(source_demand, "MAX_SOURCE_DEMAND_HYPOTHESIS_FIELD_REFERENCES", 0)

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Source contract"})

    assert refused.status_code == 422, refused.text
    message = "Source data-contract review analysis exceeds the bounded work limit. Nothing was published."
    assert refused.json()["detail"] == {
        "error_type": "source_data_contract_analysis_limit_exceeded",
        "detail": message,
        "component_id": "source",
        "component_type": "source",
        "review_kind": "source_data_contract",
    }
    _assert_nothing_published(client, events)


def test_publish_waits_for_an_open_review_without_writing_an_entry_payload_or_audit_event(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    event = _open_invented_source_review(client, session_id)
    payload_root = client.app.state.library_authority._payload_store.base_path

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Reviewed source"})

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == {
        "error_type": "interpretation_placeholder_unresolved",
        "detail": (
            "Unresolved interpretation review(s) — invented_source review for source 'source': "
            "inline_source_url_list. Open the session in the composer and decide on the open cards there, "
            "then publish it again."
        ),
        "placeholders": [],
    }
    _assert_nothing_published(client, events)

    _resolve_review(client, session_id, event.id)
    published = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Reviewed source"})

    assert published.status_code == 201, published.text
    assert events == ["published"]
    assert any(payload_root.iterdir())
    with client.app.state.session_engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(library_entries_table)).scalar_one() == 1


@pytest.mark.parametrize("kind", list(InterpretationKind), ids=lambda kind: kind.value)
def test_publish_refuses_each_pending_review_kind_through_the_route(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
    kind: InterpretationKind,
) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    pending = _state_with_pending_kind(client, session_id, kind)
    _persist_state(client, session_id, pending)

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": kind.value})

    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["error_type"] == "interpretation_placeholder_unresolved"
    assert detail["detail"].endswith("then publish it again.")
    if kind is InterpretationKind.VAGUE_TERM:
        assert detail["placeholders"] == [{"node_id": "pass", "term": "ambiguous"}]
    else:
        assert kind.value in detail["detail"]
        assert detail["placeholders"] == []
    if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
        assert "source_data_contract review for source 'source': source_data_contract" in detail["detail"]
    assert events == []


def test_publish_refuses_again_when_an_accepted_review_matter_changes(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    event = _open_invented_source_review(client, session_id)
    _resolve_review(client, session_id, event.id)
    record = asyncio.run(client.app.state.session_service.get_current_state(session_id))
    assert record is not None
    state = state_from_committed_record(record)
    [(source_name, source)] = state.sources.items()
    authoring = dict(source.options[SOURCE_AUTHORING_KEY])
    authoring["content_hash"] = "b" * 64
    changed = replace(
        state,
        sources={source_name: replace(source, options={**source.options, SOURCE_AUTHORING_KEY: authoring})},
    )
    _persist_state(client, session_id, changed)

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "Changed source"})

    assert refused.status_code == 422, refused.text
    assert "invented_source review for source 'source'" in refused.json()["detail"]["detail"]
    assert events == []
    with client.app.state.session_engine.connect() as conn:
        assert conn.execute(select(library_entries_table)).first() is None


def test_credential_title_refuses_before_library_persistence_or_audit(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    candidate = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20

    response = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": candidate})

    assert response.status_code == 422
    assert events == []
    assert client.app.state.library_audit_calls == []
    with client.app.state.session_engine.connect() as conn:
        assert conn.execute(select(library_entries_table.c.entry_id)).all() == []


def test_rejection_blocks_fork_and_requires_note(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    entry_id = published["entry_id"]
    actor.identity_id = "carol"
    blank = client.post(f"/api/library/{entry_id}/reject", json={})
    assert (blank.status_code, blank.json()["detail"]["error_type"]) == (409, "library_rejection_note_required")
    too_long = client.post(f"/api/library/{entry_id}/reject", json={"note": "x" * 4097})
    assert (too_long.status_code, too_long.json()["detail"]["error_type"]) == (409, "library_note_too_long")
    rejected = client.post(f"/api/library/{entry_id}/reject", json={"note": "needs changes"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["state"] == "rejected"
    again = client.post(f"/api/library/{entry_id}/accept", json={})
    assert (again.status_code, again.json()["detail"]["error_type"], again.json()["detail"]["current_state"]) == (
        409,
        "library_entry_already_curated",
        "rejected",
    )
    actor.identity_id = "bob"
    refused = client.post(f"/api/library/{entry_id}/fork")
    assert (refused.status_code, refused.json()["detail"]["error_type"]) == (409, "library_entry_not_forkable")


def test_disabled_curator_cannot_read_queue(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, actor, _events = library_client
    _publish(client)
    actor.identity_id = "carol"
    assert client.get("/api/library", params={"view": "queue"}).status_code == 200
    with client.app.state.session_engine.begin() as conn:
        conn.execute(
            update(identities_table)
            .where(identities_table.c.identity_id == "carol")
            .values(access_state="disabled", disabled_at=datetime.now(UTC))
        )
    assert client.get("/api/library", params={"view": "queue"}).status_code == 404


def test_publish_waits_for_a_live_state_writer_instead_of_snapshotting_stale_head(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, _actor, events = library_client
    session_id = seed_library_session(client, user_id="alice")
    service = client.app.state.session_service
    writer = service.session_operation_authority.acquire(
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    try:
        refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "stale candidate"})
    finally:
        service.session_operation_authority.release(writer)
    assert (refused.status_code, refused.json()["detail"]["error_type"]) == (409, "session_operation_conflict")
    # A lease record that cannot be read is no writer at work: the route leaves the damage to the application's
    # own answer for it (this application registers none), and nothing is published.
    other = _seed_session_with_state(client, user_id="alice")
    damage_the_record(client.app.state.session_engine, str(other))
    with pytest.raises(SessionOperationRecordDamagedError):
        client.post(f"/api/sessions/{other}/library/publish", json={"title": "from a damaged session"})
    assert events == []
    assert client.get("/api/library", params={"view": "mine"}).json()["entries"] == []
    published = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "fresh candidate"})
    assert published.status_code == 201, published.text


def test_publish_without_compartment_returns_named_refusal(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, _actor, events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    client.app.state.settings = client.app.state.settings.model_copy(update={"compartment_id": None})
    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "unmarked"})
    assert (refused.status_code, refused.json()["detail"]["error_type"]) == (409, "compartment_not_configured")
    assert events == []


def test_publishing_an_earlier_release_head_answers_the_earlier_release_409_before_any_library_write(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], tmp_path: Path
) -> None:
    """The head holds a decision review an earlier release wrote, with a term this release does not register.

    The public payload drops review rows, so the entry would lose the review.
    Publishing is refused as an earlier release's session before the payload
    is built, stored or recorded.
    """
    from elspeth.web.middleware.request_id import RequestIdMiddleware
    from elspeth.web.sessions.protocol import CompositionStateData
    from tests.helpers.earlier_release_reviews import EARLIER_RELEASE_PUBLIC_DETAIL, earlier_release_state_dict
    from tests.integration.web.conftest import _save_composition_state_with_compose_authority
    from tests.unit.web.sessions.test_routes import _install_stored_review_handlers

    client, _actor, events = library_client
    client.app.add_middleware(RequestIdMiddleware)
    _install_stored_review_handlers(client.app, tmp_path)
    session_id = _seed_session_with_state(client, user_id="alice")
    data = earlier_release_state_dict()
    asyncio.run(
        _save_composition_state_with_compose_authority(
            client.app.state.session_service,
            session_id,
            CompositionStateData(
                sources=data["sources"],
                nodes=data["nodes"],
                edges=data["edges"],
                outputs=data["outputs"],
                metadata_=data["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )
    )

    refused = client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "earlier release"})

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert type(detail.pop("request_id")) is str
    assert detail == EARLIER_RELEASE_PUBLIC_DETAIL
    assert events == []
    with client.app.state.session_engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(library_entries_table)).scalar_one() == 0


def test_publishing_a_null_metadata_head_stops_before_any_library_write(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], tmp_path: Path
) -> None:
    """Refuse a damaged graph before building a library payload."""
    from elspeth.web.middleware.request_id import RequestIdMiddleware
    from tests.helpers.earlier_release_reviews import assert_checkpoint_integrity_body
    from tests.unit.web.sessions.test_routes import _install_stored_review_handlers

    client, _actor, events = library_client
    client.app.add_middleware(RequestIdMiddleware)
    _install_stored_review_handlers(client.app, tmp_path)
    session_id = _seed_session_with_state(client, user_id="alice")
    engine = client.app.state.session_engine
    with engine.begin() as conn:
        conn.execute(
            update(composition_states_table).where(composition_states_table.c.session_id == str(session_id)).values(metadata_=null())
        )
        history = conn.execute(select(composition_states_table)).all()

    url = f"/api/sessions/{session_id}/library/publish"
    refused = client.post(url, json={"title": "Draft"})

    assert refused.status_code == 500, refused.text
    assert_checkpoint_integrity_body(refused.json())
    assert events == []
    with engine.connect() as conn:
        assert conn.execute(select(library_entries_table)).first() is None
        assert conn.execute(select(composition_states_table)).all() == history


@pytest.mark.parametrize(
    "document",
    [
        "sources:\n  PRIVATE_SOURCE_MARKER:\n    plugin: csv\n    on_success: out\n    options: {}\n",
        'sources:\n  PRIVATE_SOURCE_MARKER:\n    plugin: "null"\n    on_success: out\n    options: {}\n',
        "sources: [PRIVATE_YAML_MARKER]\n",
        *[_ordinary_failure_yaml(kind, route) for kind in ("transforms", "aggregations", "sinks") for route in (None, "", "   ")],
        # A number and a text that no saved pipeline can hold exactly.
        "sinks:\n  totals: {plugin: json, on_write_failure: discard, options: {path: out.jsonl, note: 100000000000000000000}}\n",
        'sinks:\n  totals: {plugin: json, on_write_failure: discard, options: {path: out.jsonl, note: "\\ud800"}}\n',
    ],
)
def test_fork_invalid_yaml_refuses_before_session_creation_without_private_echo(library_client, monkeypatch, document):
    client, actor, _events = library_client
    _, published = _publish(client)
    actor.identity_id = "carol"
    accepted = client.post(f"/api/library/{published['entry_id']}/accept", json={})
    assert accepted.status_code == 200
    actor.identity_id = "bob"
    authority = client.app.state.library_authority
    authorize = authority.authorize_fork_source

    def historical_source(self, **kwargs):
        # Exercise the real authority read, then supply the older authored
        # payload at its owned return seam. Authorization is not bypassed.
        return replace(authorize(**kwargs), payload_yaml=document)

    monkeypatch.setattr(RepositoryLibraryAuthority, "authorize_fork_source", historical_source)
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        before = conn.execute(select(func.count()).select_from(sessions_table)).scalar_one()
    response = client.post(f"/api/library/{published['entry_id']}/fork")
    assert response.status_code == 400
    assert "explicit non-empty failure choices" in response.text
    assert "private_" not in response.text.casefold()
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == before


def test_fork_passes_exact_frozen_yaml_and_provenance_to_seed_seam(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, actor, _events = library_client
    source_session_id, published = _publish(client)
    actor.identity_id = "carol"
    accepted = client.post(f"/api/library/{published['entry_id']}/accept", json={})
    assert accepted.status_code == 200, accepted.text
    actor.identity_id = "bob"
    received: list[dict[str, object]] = []

    async def seed(**kwargs: object) -> SimpleNamespace:
        received.append(kwargs)
        return SimpleNamespace(id="seeded-state-id")

    client.app.state.library_state_seeder = seed
    forked = client.post(f"/api/library/{published['entry_id']}/fork")
    assert forked.status_code == 201, forked.text
    new_session = asyncio.run(client.app.state.session_service.get_session(UUID(forked.json()["session_id"])))
    assert new_session.user_id == "bob" and new_session.forked_from_session_id is None
    assert forked.json()["state_id"] == "seeded-state-id"
    assert len(received) == 1
    body = received[0]["body"]
    assert hashlib.sha256(body.yaml.encode("utf-8")).hexdigest() == published["payload_digest"]
    assert received[0]["session"].id == new_session.id
    assert received[0]["composer_meta_updates"] == {
        "library_fork": {
            "entry_id": published["entry_id"],
            "payload_digest": published["payload_digest"],
            "published_from_session_id": str(source_session_id),
            "compartment_id": "test-compartment",
            "version": 1,
        }
    }


def test_library_fork_rechecks_content_protection_routes(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, actor, _events = library_client
    _, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    seed = seed_state_from_runtime_yaml
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(client.app.state.catalog_service)
    resolver = create_autospec(WebSecretResolver, instance=True)
    resolver.list_refs.return_value = []

    async def seed_with_shared_route(**kwargs: Any) -> Any:
        kwargs["body"] = kwargs["body"].model_copy(update={"yaml": _runtime_yaml(on_error="main")})
        return await seed(**kwargs)

    monkeypatch.setattr(client.app.state, "plugin_snapshot_factory", StaticPluginSnapshotFactory(snapshot))
    client.app.state.scoped_secret_resolver = resolver
    monkeypatch.setattr(client.app.state, "library_state_seeder", seed_with_shared_route, raising=False)

    response = client.post(f"/api/library/{published['entry_id']}/fork")

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_code"] == "content_protection_error_route_shares_output"


@pytest.mark.parametrize("kind", ["transforms", "aggregations", "sinks"])
@pytest.mark.parametrize("route", ["discard", " discard "])
def test_fork_requires_exact_ordinary_failure_choices(library_client, monkeypatch, kind, route):
    client, actor, _events = library_client
    _, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    authorize = client.app.state.library_authority.authorize_fork_source
    document = _ordinary_failure_yaml(kind, route)

    def historical_source(self, **kwargs):
        return replace(authorize(**kwargs), payload_yaml=document)

    monkeypatch.setattr(RepositoryLibraryAuthority, "authorize_fork_source", historical_source)
    received = []

    async def seed(**kwargs):
        received.append(kwargs)
        return SimpleNamespace(id="seeded-state-id")

    client.app.state.library_state_seeder = seed
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        before = conn.execute(select(func.count()).select_from(sessions_table)).scalar_one()
    response = client.post(f"/api/library/{published['entry_id']}/fork")
    if route != route.strip():
        assert response.status_code == 400 and "leading or trailing whitespace" in response.text
        assert "Ask its publisher" in response.text and not received
        with engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == before
        document = _ordinary_failure_yaml(kind, route.strip())
        response = client.post(f"/api/library/{published['entry_id']}/fork")
    assert response.status_code == 201, response.text
    assert len(received) == 1
    assert received[0]["body"].yaml == document
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == before + 1


@pytest.mark.parametrize("step", [composition_state_from_runtime_yaml, require_no_credential_material_in_state])
def test_a_request_is_answered_during_a_long_step_of_a_fork(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch, step: Callable[..., Any]
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"

    async def seed(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(id="seeded-state-id")

    client.app.state.library_state_seeder = seed
    probe = WorkerProbe()
    monkeypatch.setattr(library_routes, step.__name__, probe.wrap(step))

    async def fork_and_list(http_client: AsyncClient) -> tuple[Response, Response]:
        return await answer_during_probe(
            probe,
            http_client.post(f"/api/library/{published['entry_id']}/fork"),
            lambda: http_client.get("/api/sessions"),
        )

    forked, listed = client.run_in_one_loop(fork_and_list)

    assert probe.outcomes == [True]  # The list was answered before the fork went on.
    assert listed.status_code == 200, listed.text
    assert forked.status_code == 201, forked.text


def test_a_fork_with_a_credential_in_an_option_is_refused_and_creates_no_session(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    credential = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    document = _ordinary_failure_yaml("sinks", "discard").replace("outputs/out.json", f"outputs/{credential}.json")
    assert credential in document
    authorize = client.app.state.library_authority.authorize_fork_source

    def stored_source(self: RepositoryLibraryAuthority, **kwargs: Any) -> Any:
        return replace(authorize(**kwargs), payload_yaml=document)

    monkeypatch.setattr(RepositoryLibraryAuthority, "authorize_fork_source", stored_source)
    seeded: list[object] = []

    async def seed(**kwargs: object) -> SimpleNamespace:
        seeded.append(kwargs)
        return SimpleNamespace(id="seeded-state-id")

    client.app.state.library_state_seeder = seed
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        before = conn.execute(select(func.count()).select_from(sessions_table)).scalar_one()

    with pytest.raises(CredentialMaterialRefused) as refusal:  # The application answers it with 422.
        client.post(f"/api/library/{published['entry_id']}/fork")

    assert credential not in str(refusal.value.to_payload())
    assert seeded == []
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == before


def test_fork_keeps_one_character_written_as_two_escapes(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, actor, _events = library_client
    _, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    authorize = client.app.state.library_authority.authorize_fork_source

    def stored_source(
        self: RepositoryLibraryAuthority, *, entry_id: str, forker_identity_id: str, provider: IdentityProviderType
    ) -> LibraryForkSource:
        source = authorize(entry_id=entry_id, forker_identity_id=forker_identity_id, provider=provider)
        document = _ordinary_failure_yaml("sinks", "discard").replace("path: outputs/out.json", r'note: "\ud83d\ude00"')
        return replace(source, payload_yaml=document)

    monkeypatch.setattr(RepositoryLibraryAuthority, "authorize_fork_source", stored_source)
    resolver = create_autospec(WebSecretResolver, instance=True)
    resolver.list_refs.return_value = []
    client.app.state.scoped_secret_resolver = resolver
    client.app.state.library_state_seeder = seed_state_from_runtime_yaml
    forked = client.post(f"/api/library/{published['entry_id']}/fork")
    assert forked.status_code == 201, forked.text
    opened = client.get(f"/api/sessions/{forked.json()['session_id']}/state")
    assert opened.status_code == 200, opened.text
    assert opened.json()["id"] == forked.json()["state_id"]
    assert opened.json()["outputs"][0]["options"]["note"] == "😀"


@pytest.mark.parametrize("bad_header", [False, True])
def test_a_fork_that_could_not_be_opened_is_refused_and_creates_no_session(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch, bad_header: bool
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    authorize = client.app.state.library_authority.authorize_fork_source
    reason = "Check — pages"

    def stored_source(self: RepositoryLibraryAuthority, **kwargs: Any) -> Any:
        source = authorize(**kwargs)
        document = yaml.safe_load(source.payload_yaml)
        if bad_header:
            step = document["transforms"][0]
            step["name"] = "fetch"
            step["plugin"] = "web_scrape"
            step["options"] = {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {"scraping_reason": reason, "abuse_contact": "ops@dta.gov.au"},
            }
        else:
            document["sources"] = {name.upper(): written for name, written in document["sources"].items()}
        return replace(source, payload_yaml=yaml.safe_dump(document, sort_keys=False))

    monkeypatch.setattr(RepositoryLibraryAuthority, "authorize_fork_source", stored_source)
    seeded: list[str] = []

    async def seed(*, body: ImportStateYamlRequest, **kwargs: object) -> SimpleNamespace:
        seeded.append(body.yaml)
        return SimpleNamespace(id="seeded-state-id")

    client.app.state.library_state_seeder = seed
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        before = conn.execute(select(func.count()).select_from(sessions_table)).scalar_one()

    refused = client.post(f"/api/library/{published['entry_id']}/fork")

    assert refused.status_code == 400, refused.text
    if bad_header:
        assert "Step fetch" in refused.json()["detail"]
        assert "http.scraping_reason: replace U+2014 with '-'" in refused.json()["detail"]
    else:
        assert "must be lowercase" in refused.json()["detail"]
    assert refused.json()["detail"].endswith("Ask its publisher to correct the pipeline and publish it again.")
    assert seeded == []
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == before
    if bad_header:
        reason = reason.replace("—", "-")
        retried = client.post(f"/api/library/{published['entry_id']}/fork")
        assert retried.status_code == 201, retried.text
        (written,) = seeded
        assert yaml.safe_load(written)["transforms"][0]["options"]["http"]["scraping_reason"] == "Check - pages"


def test_fork_archives_new_session_if_seed_raises_internal_error(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    before = client.get("/api/sessions").json()
    created: list[UUID] = []

    async def failing_seed(**kwargs: object) -> None:
        session = kwargs["session"]
        assert isinstance(session, SessionRecord)
        created.append(session.id)
        raise RuntimeError("seed failed after session creation")

    client.app.state.library_state_seeder = failing_seed
    with pytest.raises(RuntimeError, match="seed failed after session creation"):
        client.post(f"/api/library/{published['entry_id']}/fork")
    assert len(created) == 1
    with pytest.raises(SessionNotFoundError):
        asyncio.run(client.app.state.session_service.get_session(created[0]))
    assert client.get("/api/sessions").json() == before


def test_fork_archive_cancellation_escapes_unchanged(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation raised while archiving a failed fork escapes as itself.

    The seed failure does not replace it, and it is not counted as an
    archive failure.
    """
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    seed_error = RuntimeError("seed failed after session creation")
    cancellation = asyncio.CancelledError("archive cancelled")
    archived: list[UUID] = []
    telemetry = build_sessions_telemetry()
    counter = telemetry.import_archive_failed_total

    async def failing_seed(**_kwargs: object) -> None:
        raise seed_error

    async def cancelled_archive(session_id: UUID) -> None:
        archived.append(session_id)
        raise cancellation

    client.app.state.library_state_seeder = failing_seed
    client.app.state.sessions_telemetry = telemetry
    monkeypatch.setattr(client.app.state.session_service, "archive_session", cancelled_archive)

    async def post_fork(http_client: AsyncClient) -> BaseException:
        try:
            await http_client.post(f"/api/library/{published['entry_id']}/fork")
        except BaseException as error:
            return error
        raise AssertionError("fork completed normally")

    error = client.run_in_one_loop(post_fork)

    assert error is cancellation
    assert error.__cause__ is None
    assert len(archived) == 1
    assert counter.calls == []


def test_cancelled_library_fork_creation_archives_completed_session(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, actor, _events = library_client
    _, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    session_id = uuid4()
    create_started = asyncio.Event()
    finish_create = asyncio.Event()
    archived: list[UUID] = []

    class BlockedSessionService:
        async def create_session(self, user_id: str, title: str, auth_provider_type: str) -> SimpleNamespace:
            create_started.set()
            await finish_create.wait()
            return SimpleNamespace(id=session_id)

        async def archive_session(self, created_id: UUID) -> None:
            archived.append(created_id)

    client.app.state.session_service = BlockedSessionService()

    async def seed(**kwargs: object) -> SimpleNamespace:
        raise AssertionError("seed must not run after cancellation")

    client.app.state.library_state_seeder = seed

    async def cancel_mid_create(http_client: AsyncClient) -> None:
        request_task = asyncio.create_task(http_client.post(f"/api/library/{published['entry_id']}/fork"))
        try:
            await asyncio.wait_for(create_started.wait(), timeout=60)
        except TimeoutError:
            if request_task.done():
                await request_task
            raise
        request_task.cancel("fork cancelled")
        finish_create.set()
        with pytest.raises(asyncio.CancelledError, match="fork cancelled"):
            await request_task

    client.run_in_one_loop(cancel_mid_create)
    assert archived == [session_id]


def test_recall_committed_before_fork_authorization_refuses(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    assert client.post(f"/api/library/{published['entry_id']}/recall", json={}).status_code == 200
    actor.identity_id = "bob"
    refused = client.post(f"/api/library/{published['entry_id']}/fork")
    assert (refused.status_code, refused.json()["detail"]["error_type"], refused.json()["detail"]["current_state"]) == (
        409,
        "library_entry_not_forkable",
        "recalled",
    )


@pytest.mark.parametrize("ineligible", ["revoked_user", "disabled", "wrong_provider"])
def test_fork_requires_a_live_same_provider_user(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
    ineligible: str,
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    engine = client.app.state.session_engine
    with engine.begin() as conn:
        if ineligible == "revoked_user":
            conn.execute(
                update(identity_roles_table)
                .where(identity_roles_table.c.identity_id == "bob", identity_roles_table.c.role == "user")
                .values(revoked_at=datetime.now(UTC))
            )
        elif ineligible == "disabled":
            conn.execute(
                update(identities_table)
                .where(identities_table.c.identity_id == "bob")
                .values(access_state="disabled", disabled_at=datetime.now(UTC))
            )
        else:
            conn.execute(update(identities_table).where(identities_table.c.identity_id == "bob").values(provider="google"))
    actor.identity_id = "bob"
    before = client.get("/api/sessions").json()
    refused = client.post(f"/api/library/{published['entry_id']}/fork")
    assert (refused.status_code, refused.json()["detail"]["error_type"]) == (403, "user_role_required")
    assert client.get("/api/sessions").json() == before


def test_fork_without_seed_wiring_refuses_before_session_creation(
    library_client: tuple[SyncASGITestClient, _Actor, list[str]],
) -> None:
    client, actor, _events = library_client
    _session_id, published = _publish(client)
    actor.identity_id = "carol"
    assert client.post(f"/api/library/{published['entry_id']}/accept", json={}).status_code == 200
    actor.identity_id = "bob"
    before = client.get("/api/sessions").json()
    refused = client.post(f"/api/library/{published['entry_id']}/fork")
    assert (refused.status_code, refused.json()["detail"]["error_type"]) == (503, "library_seed_unavailable")
    assert client.get("/api/sessions").json() == before


def test_governance_off_refuses_every_library_route(library_client: tuple[SyncASGITestClient, _Actor, list[str]]) -> None:
    client, _actor, _events = library_client
    session_id = _seed_session_with_state(client, user_id="alice")
    client.app.state.settings = client.app.state.settings.model_copy(update={"workflow_governance": "off"})
    calls = (
        client.post(f"/api/sessions/{session_id}/library/publish", json={"title": "t"}),
        client.get("/api/library"),
        client.post("/api/library/missing/accept", json={}),
        client.post("/api/library/missing/fork"),
    )
    assert [(call.status_code, call.json()["detail"]["error_type"]) for call in calls] == [(409, "workflow_governance_off")] * len(calls)
