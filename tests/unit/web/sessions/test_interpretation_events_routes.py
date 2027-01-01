"""HTTP-route tests for Phase 5b interpretation events (Tasks 6 + opt_out_summary).

Covers POST /resolve, GET /interpretations, and GET /opt_out_summary on the
:func:`create_session_router` surface.  Test numbering mirrors the spec at
``docs/composer/ux-redesign-2026-05/18a-phase-5b-backend.md`` Task 6 §Tests
(spec tests 1-13) plus the opt_out_summary tests pulled in here (F-22, 18-20).

Fixture model: the shared ``test_client`` from ``tests/unit/web/conftest.py``
provides an in-memory SQLite engine, ``SessionServiceImpl``, and an auth
override returning ``alice``.  IDOR tests seed a session owned by ``bob`` so
the verifier raises 404 for alice's request.

The test file does NOT bypass any production code paths — every assertion
goes through the registered route handler, the service method, and the SQL
schema as a full stack.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert, null, select, update

from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationKind,
    InterpretationSource,
)
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.canonical import stable_hash
from elspeth.web.app import create_app
from elspeth.web.composer.source_demand import SOURCE_DATA_CONTRACT_USER_TERM, build_source_data_contract_draft
from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    InconsistentSessionDataError,
    UnregisteredStoredDecisionReviewError,
    prompt_review_draft_from_options,
)
from elspeth.web.middleware.request_id import RequestIdMiddleware
from elspeth.web.sessions.models import (
    composition_states_table,
    interpretation_events_table,
    prompt_file_approvals_table,
    prompt_review_snapshots_table,
    session_operation_fences_table,
)
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateProvenance,
    CompositionStateRecord,
)
from elspeth.web.sessions.service import SessionServiceImpl
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.earlier_release_reviews import (
    EARLIER_RELEASE_NODE_ID,
    EARLIER_RELEASE_PUBLIC_DETAIL,
    EARLIER_RELEASE_USER_TERM,
    earlier_release_row,
    earlier_release_state_dict,
)
from tests.unit.web.conftest import _make_session as _make_session_row


def _make_session(conn: Any, **kwargs: Any) -> None:
    _make_session_row(conn, **kwargs)
    session_id = kwargs["session_id"]
    created_at = datetime.now(UTC)
    conn.execute(
        insert(session_operation_fences_table).values(
            session_id=session_id,
            operation_id=f"create-{session_id}",
            lease_token=f"create-token-{session_id}",
            operation_kind=SessionOperationKind.CREATE.value,
            owner_instance_id="interpretation-routes-test-owner",
            operation_epoch=1,
            lease_expires_at=created_at,
            released_at=created_at,
        )
    )


async def _save_composition_state(
    service: SessionServiceImpl,
    session_id: UUID,
    state: CompositionStateData,
    *,
    provenance: CompositionStateProvenance,
) -> CompositionStateRecord:
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        return await service.save_composition_state(
            session_id,
            state,
            provenance=provenance,
            session_operation_context=context,
        )
    finally:
        await service._run_sync(service.session_operation_authority.release, context)


async def _post(test_client: TestClient, url: str, *, json: dict[str, Any]) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=test_client.app),
        base_url="http://test",
        cookies=test_client.cookies,
    ) as client:
        response = await client.post(url, json=json)
        test_client.cookies.update(response.cookies)
        return response


async def _get(test_client: TestClient, url: str) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=test_client.app),
        base_url="http://test",
        cookies=test_client.cookies,
    ) as client:
        response = await client.get(url)
        test_client.cookies.update(response.cookies)
        return response


def _llm_node(
    *,
    node_id: str = "llm_transform_1",
    user_term: str = "cool",
    model: str | None = "anthropic/claude-opus-4-7",
    model_version: str | None = "2026-05-01",
) -> dict[str, Any]:
    """Return a production-serialized LLM node carrying one placeholder.

    Shape note: ``prompt_template`` lives inside ``options`` because that is
    the field ``_patch_llm_transform_prompt`` reads and the field NodeSpec
    surfaces to the runtime YAML generator. The returned dict comes from
    ``CompositionState.to_dict()`` so route tests exercise the production
    ``node_type``/``plugin`` discriminator rather than a private ``kind``
    fixture.
    """
    options: dict[str, Any] = {
        "prompt_template": f"Rate how {{{{interpretation:{user_term}}}}} this is.",
    }
    if model is not None:
        options["model"] = model
    if model_version is not None:
        options["model_version"] = model_version
    state = CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="llm",
                input="input",
                on_success="out",
                on_error="quarantine",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Phase 5b Routes Test", description=""),
        version=1,
    )
    node = state.to_dict()["nodes"][0]
    return node


def _prompt_template_review_node(*, node_id: str = "identify_colour") -> dict[str, Any]:
    prompt_template = "Read {{ row.html }} and return JSON."
    state = CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="out",
                on_error="quarantine",
                options={
                    "prompt_template": prompt_template,
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "prompt_template_review",
                            "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                            "user_term": f"llm_prompt_template:{node_id}",
                            "status": "pending",
                            "draft": prompt_template,
                            "event_id": None,
                            "accepted_value": None,
                            "accepted_artifact_hash": None,
                            "resolved_prompt_template_hash": None,
                        }
                    ],
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Phase 5b Routes Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _llm_generated_source(*, draft: str = "https://example.gov.au") -> dict[str, Any]:
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={
                "path": "/tmp/generated.csv",
                SOURCE_AUTHORING_KEY: {
                    "modality": CreationModality.LLM_GENERATED.value,
                    "content_hash": sha256(draft.encode("utf-8")).hexdigest(),
                    "review_event_id": None,
                    "resolved_kind": None,
                },
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": "source_review",
                        "kind": InterpretationKind.INVENTED_SOURCE.value,
                        "user_term": "inline_source_url_list",
                        "status": "pending",
                        "draft": draft,
                        "event_id": None,
                        "accepted_value": None,
                        "accepted_artifact_hash": None,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            },
            on_validation_failure="quarantine",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Phase 5b Routes Test", description=""),
        version=1,
    )
    source = state.to_dict()["sources"][SOURCE_COMPONENT_ID]
    assert source is not None
    return source


def _uploaded_source_contract_state(csv_path: str, *, required_fields: list[str]) -> dict[str, Any]:
    """Build a real uploaded-source graph whose LLM consumer owns demand."""
    return CompositionState(
        source=None,
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="source",
                options={"path": csv_path},
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec(
                id="rate",
                node_type="transform",
                plugin="llm",
                input="source",
                on_success="rated",
                on_error="discard",
                options={
                    "prompt_template": "Rate {{ row.colour }}",
                    "model": "gpt-test",
                    "schema": {"mode": "observed"},
                    "required_input_fields": required_fields,
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Data contract route test", description=""),
        version=1,
    ).to_dict()


async def _seed_session_with_pending_event(
    test_client: TestClient,
    *,
    session_id: UUID | None = None,
    user_id: str = "alice",
    node: dict[str, Any] | None = None,
    user_term: str = "cool",
    kind: InterpretationKind = InterpretationKind.VAGUE_TERM,
    llm_draft: str = "Innovative and creative",
) -> dict[str, Any]:
    """Insert a session row + composition state + pending interpretation event."""
    sid = session_id if session_id is not None else uuid4()
    node = node if node is not None else _llm_node(user_term=user_term)
    service: SessionServiceImpl = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id=user_id)
    state = await _save_composition_state(
        service,
        sid,
        CompositionStateData(
            nodes=[node],
            metadata_=CompositionState(
                source=None,
                nodes=(),
                edges=(),
                outputs=(),
                metadata=PipelineMetadata(name="Phase 5b Routes Test", description=""),
                version=1,
            ).to_dict()["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=sid,
            composition_state_id=state.id,
            affected_node_id=node["id"],
            tool_call_id="call_42",
            user_term=user_term,
            kind=kind,
            llm_draft=llm_draft,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    return {"session_id": sid, "state": state, "event": event}


async def _seed_session_with_source_pending_event(test_client: TestClient, *, draft: str = "https://example.gov.au") -> dict[str, Any]:
    sid = uuid4()
    service: SessionServiceImpl = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id="alice")
    state = await _save_composition_state(
        service,
        sid,
        CompositionStateData(
            source=_llm_generated_source(draft=draft),
            nodes=[],
            metadata_={"name": "Phase 5b Routes Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=sid,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft=draft,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    return {"session_id": sid, "state": state, "event": event}


# --------------------------------------------------------------------------- #
# POST /resolve happy paths
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "accept"])
@pytest.mark.parametrize("prose", ["Synthetic document evidence. ", "合成文書の根拠。"])
async def test_large_staged_source_review_survives_http_projection(test_client: TestClient, operation: str, prose: str) -> None:
    draft = "url,label\nhttps://example.gov.au/a," + prose * 1200 + "\n"
    assert len(draft) > 8192
    seeded = await _seed_session_with_source_pending_event(test_client, draft=draft)
    service: SessionServiceImpl = test_client.app.state.session_service
    session_id = seeded["session_id"]
    event_id = seeded["event"].id
    before = await service.list_interpretation_events(session_id, status="pending")
    assert len(before) == 1 and before[0].llm_draft == draft
    if operation == "list":
        try:
            response = await _get(test_client, f"/api/sessions/{session_id}/interpretations")
        finally:
            assert await service.list_interpretation_events(session_id, status="pending") == before
        assert response.status_code == 200, response.text
        assert response.json()["events"][0]["llm_draft"] == draft
        assert await service.list_interpretation_events(session_id, status="pending") == before
    else:
        try:
            response = await _post(
                test_client,
                f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
                json={"choice": "accepted_as_drafted"},
            )
        finally:
            # Resolution is durable before HTTP projection, including on the
            # original failing read-model boundary. Do not retry the write.
            rows = await service.list_interpretation_events(session_id, status="all")
            assert len(rows) == 1
            assert rows[0].choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
            assert rows[0].llm_draft == rows[0].accepted_value == draft
            assert rows[0].composition_state_id == seeded["state"].id
            head = await service.get_composition_head(session_id)
            assert head.state_id is not None
            durable = await service.get_state(UUID(str(head.state_id)))
            assert durable.version == seeded["state"].version + 1
            assert durable.sources is not None
            durable_options = durable.sources[SOURCE_COMPONENT_ID]["options"]
            expected_hash = sha256(draft.encode("utf-8")).hexdigest()
            assert durable_options[SOURCE_AUTHORING_KEY]["content_hash"] == expected_hash
            assert durable_options[SOURCE_AUTHORING_KEY]["review_event_id"] == str(event_id)
            assert durable_options[SOURCE_AUTHORING_KEY]["resolved_kind"] == InterpretationKind.INVENTED_SOURCE.value
            requirement = durable_options[INTERPRETATION_REQUIREMENTS_KEY][0]
            assert requirement["status"] == "resolved"
            assert requirement["accepted_artifact_hash"] == expected_hash
            assert requirement["accepted_value"] == draft
            assert requirement["event_id"] == str(event_id)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["event"]["llm_draft"] == body["event"]["accepted_value"] == draft
        assert body["event"]["composition_state_id"] == str(seeded["state"].id)
        assert body["event"]["arguments_hash"] == rows[0].arguments_hash
        assert body["event"]["hash_domain_version"] == rows[0].hash_domain_version == "v2"
        assert rows[0].arguments_hash == stable_hash(
            {
                "session_id": str(session_id),
                "composition_state_id": str(seeded["state"].id),
                "affected_node_id": SOURCE_COMPONENT_ID,
                "tool_call_id": "call_source_review",
                "user_term": "inline_source_url_list",
                "kind": InterpretationKind.INVENTED_SOURCE.value,
                "llm_draft": draft,
                "accepted_value": draft,
                "actor": rows[0].actor,
                "model_identifier": rows[0].model_identifier,
                "model_version": rows[0].model_version,
                "provider": rows[0].provider,
                "composer_skill_hash": rows[0].composer_skill_hash,
            }
        )
        assert body["new_state"]["version"] == seeded["state"].version + 1
        assert body["new_state"]["id"] == str(durable.id) == str(head.state_id)
        returned_options = body["new_state"]["sources"][SOURCE_COMPONENT_ID]["options"]
        assert returned_options[SOURCE_AUTHORING_KEY] == durable_options[SOURCE_AUTHORING_KEY]
        # HTTP arrays are lists; the owned durable record freezes them as tuples.
        assert tuple(returned_options[INTERPRETATION_REQUIREMENTS_KEY]) == durable_options[INTERPRETATION_REQUIREMENTS_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "accept"])
async def test_large_review_does_not_widen_session_authorization(test_client: TestClient, operation: str) -> None:
    draft = "Synthetic private review. " * 400
    seeded = await _seed_session_with_pending_event(test_client, user_id="bob", llm_draft=draft)
    service: SessionServiceImpl = test_client.app.state.session_service
    before = await service.list_interpretation_events(seeded["session_id"], status="all")
    url = f"/api/sessions/{seeded['session_id']}/interpretations"
    if operation == "list":
        response = await _get(test_client, url)
    else:
        response = await _post(test_client, f"{url}/{seeded['event'].id}/resolve", json={"choice": "accepted_as_drafted"})
    assert response.status_code == 404
    assert draft not in response.text
    assert "Synthetic private review." not in response.text
    assert await service.list_interpretation_events(seeded["session_id"], status="all") == before


@pytest.mark.asyncio
async def test_01_resolve_accepted_as_drafted_returns_resolved_event_and_advanced_state(
    test_client: TestClient,
) -> None:
    """Spec test 1: accepted_as_drafted ⇒ accepted_value == llm_draft and version+1."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    event_id = seeded["event"].id
    initial_version = seeded["state"].version

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["event"]["choice"] == "accepted_as_drafted"
    assert body["event"]["kind"] == "vague_term"
    assert body["event"]["accepted_value"] == "Innovative and creative"
    assert body["event"]["resolved_at"] is not None
    # Composition state version advances by 1 (interpretation_resolve provenance).
    assert body["new_state"]["version"] == initial_version + 1


@pytest.mark.asyncio
async def test_02_resolve_amended_returns_amended_value_as_accepted(
    test_client: TestClient,
) -> None:
    """Spec test 2: amended + valid amended_value ⇒ accepted_value == amended_value."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    event_id = seeded["event"].id

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "amended", "amended_value": "Strikingly original"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["event"]["choice"] == "amended"
    assert body["event"]["accepted_value"] == "Strikingly original"


@pytest.mark.asyncio
async def test_19_resolve_records_runtime_model_snapshot_from_current_state(
    test_client: TestClient,
) -> None:
    """F-19 supplementary: runtime_model_*_at_resolve carry node config values."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    event_id = seeded["event"].id

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["event"]["runtime_model_identifier_at_resolve"] == "anthropic/claude-opus-4-7"
    assert body["event"]["runtime_model_version_at_resolve"] == "2026-05-01"


@pytest.mark.asyncio
async def test_19b_resolve_runtime_model_nulls_when_node_has_no_model_config(
    test_client: TestClient,
) -> None:
    """F-19 absence handling: missing ``model`` key ⇒ NULL on the audit row."""
    seeded = await _seed_session_with_pending_event(
        test_client,
        node=_llm_node(model=None, model_version=None),
    )
    session_id = seeded["session_id"]
    event_id = seeded["event"].id

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["event"]["runtime_model_identifier_at_resolve"] is None
    assert body["event"]["runtime_model_version_at_resolve"] is None


# --------------------------------------------------------------------------- #
# POST /resolve validation failures (Pydantic 422)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_03_resolve_amended_without_amended_value_returns_422(
    test_client: TestClient,
) -> None:
    """Spec test 3: choice=amended without amended_value → 422 (model_validator)."""
    seeded = await _seed_session_with_pending_event(test_client)
    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended"},
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_04_resolve_accepted_with_amended_value_returns_422(
    test_client: TestClient,
) -> None:
    """Spec test 4: choice=accepted_as_drafted WITH amended_value → 422."""
    seeded = await _seed_session_with_pending_event(test_client)
    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted", "amended_value": "drift"},
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_05_resolve_opted_out_choice_returns_422(test_client: TestClient) -> None:
    """Spec test 5: choice=opted_out → 422 (Literal restricts the field set)."""
    seeded = await _seed_session_with_pending_event(test_client)
    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "opted_out"},
    )
    assert response.status_code == 422, response.text


# --------------------------------------------------------------------------- #
# POST /resolve semantic-error mappings
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_06_double_resolve_returns_409(test_client: TestClient) -> None:
    """Spec test 6: TOCTOU — second resolve for same event → 409 (already resolved)."""
    seeded = await _seed_session_with_pending_event(test_client)
    url = f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve"
    first = await _post(test_client, url, json={"choice": "accepted_as_drafted"})
    assert first.status_code == 200, first.text

    second = await _post(test_client, url, json={"choice": "amended", "amended_value": "different"})
    assert second.status_code == 409, second.text


@pytest.mark.asyncio
async def test_07_resolve_unknown_event_id_returns_404(test_client: TestClient) -> None:
    """Spec test 7: unknown event_id → 404 (IDOR-safe; not 500)."""
    sid = uuid4()
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id="alice")
    bogus_event_id = uuid4()
    response = await _post(
        test_client,
        f"/api/sessions/{sid}/interpretations/{bogus_event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_08_resolve_event_from_different_session_returns_404(
    test_client: TestClient,
) -> None:
    """Spec test 8: event_id from a DIFFERENT session (alice owns both) → 404."""
    seeded_a = await _seed_session_with_pending_event(test_client)
    seeded_b = await _seed_session_with_pending_event(test_client)

    # Try to resolve session-B's event_id via session-A's path.  Both sessions
    # belong to alice, so ownership succeeds for session-A's path — but the
    # service's WHERE filter on session_id rejects the cross-session event.
    response = await _post(
        test_client,
        f"/api/sessions/{seeded_a['session_id']}/interpretations/{seeded_b['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_prompt_snapshot_route_refuses_non_owner_before_read(test_client: TestClient) -> None:
    node = _llm_node(user_term="file")
    node["options"] = _options_with_default_prompt_template_review(node_id=node["id"], plugin="llm", options=node["options"])
    seeded = await _seed_session_with_pending_event(
        test_client,
        user_id="bob",
        node=node,
        user_term="llm_prompt_template:llm_transform_1",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft=node["options"]["prompt_template"],
    )
    # A present snapshot row makes this an authorization test: without the
    # ownership check the reader reaches the row and this request cannot 404.
    # Surfacing stores the row for every prompt card, inline ones included.
    with test_client.app.state.phase3_engine.connect() as conn:
        stored = conn.execute(
            select(prompt_review_snapshots_table.c.event_id).where(prompt_review_snapshots_table.c.event_id == str(seeded["event"].id))
        ).all()
    assert len(stored) == 1
    response = await _get(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/prompt",
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_08b_resolve_existing_event_with_consumed_placeholder_returns_422(
    test_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolution rejects a pending card whose placeholder is missing from the current prompt."""
    from elspeth.web.sessions import pending_interpretation

    seeded = await _seed_session_with_pending_event(test_client)
    service: SessionServiceImpl = test_client.app.state.session_service
    session_id = seeded["session_id"]
    node = _llm_node()
    node["options"]["prompt_template"] = "No interpretation placeholder remains."
    draft = CompositionStateData(nodes=[node], metadata_=seeded["state"].metadata_, is_valid=True)
    # Keep the card open for resolution when this save removes its placeholder.
    with monkeypatch.context() as save:
        save.setattr(pending_interpretation, "_vague_term_placeholders", lambda *_args, **_kwargs: [object()])
        await _save_composition_state(service, session_id, draft, provenance="tool_call")

    (event,) = await service.list_interpretation_events(session_id, status="all")
    assert event.id == seeded["event"].id
    assert event.choice is InterpretationChoice.PENDING

    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "interpretation_placeholder_unavailable"


@pytest.mark.parametrize(
    ("reviewed_fields", "current_fields", "remove_source", "expected_current"),
    [
        pytest.param(["colour"], ["colour", "size"], False, "[colour, size]", id="demand-grows"),
        pytest.param(["colour", "size"], ["colour"], False, "[colour]", id="demand-shrinks"),
    ],
)
@pytest.mark.asyncio
async def test_resolve_source_data_contract_drift_names_source_and_field_change(
    test_client: TestClient,
    tmp_path: Path,
    reviewed_fields: list[str],
    current_fields: list[str],
    remove_source: bool,
    expected_current: str,
) -> None:
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,size\nred,10\n", encoding="utf-8")
    session_id = uuid4()
    service: SessionServiceImpl = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(session_id), user_id="alice")

    surfaced = _uploaded_source_contract_state(str(csv_path), required_fields=reviewed_fields)
    surfaced_state = await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources=surfaced["sources"],
            nodes=surfaced["nodes"],
            metadata_={"name": "Data contract route test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfaced_state.id,
            affected_node_id="source",
            tool_call_id="call_data_contract",
            user_term=SOURCE_DATA_CONTRACT_USER_TERM,
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            llm_draft=build_source_data_contract_draft(reviewed_fields, ("colour", "size")),
            model_identifier="anthropic/test-model",
            model_version="1",
            provider="anthropic",
            composer_skill_hash="0" * 64,
        )
    ).event

    drifted = _uploaded_source_contract_state(str(csv_path), required_fields=current_fields)
    await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources={} if remove_source else drifted["sources"],
            nodes=drifted["nodes"],
            metadata_={"name": "Data contract route test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event.id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "interpretation_source_data_contract_drift"
    reviewed = f"[{', '.join(reviewed_fields)}]"
    assert detail["message"] == (
        f"The demanded-field contract for source 'source' changed from {reviewed} to {expected_current} "
        "after this review was shown. Reload the session and review the current source data contract."
    )
    assert "LLM" not in detail["message"]
    assert "prompt" not in detail["message"].lower()
    assert "node" not in detail["message"].lower()


@pytest.mark.parametrize(
    ("current_fields", "remove_source"),
    [
        pytest.param([], False, id="demand-disappears"),
        pytest.param(["colour"], True, id="source-removed"),
    ],
)
@pytest.mark.asyncio
async def test_resolve_after_site_death_says_the_pipeline_changed_not_eternal_drift(
    test_client: TestClient,
    tmp_path: Path,
    current_fields: list[str],
    remove_source: bool,
) -> None:
    """A commit that EXTINGUISHES the review site (demand collapses, or the
    source is removed) supersedes the pending card in the same transaction
    (elspeth-d73139155a), so a late Acknowledge gets the ordinary 409
    refusal of a replaced card — never the old unactionable drift alert whose
    'reload and review' instruction re-rendered the same dead card."""
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,size\nred,10\n", encoding="utf-8")
    session_id = uuid4()
    service: SessionServiceImpl = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(session_id), user_id="alice")

    surfaced = _uploaded_source_contract_state(str(csv_path), required_fields=["colour"])
    surfaced_state = await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources=surfaced["sources"],
            nodes=surfaced["nodes"],
            metadata_={"name": "Data contract route test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfaced_state.id,
            affected_node_id="source",
            tool_call_id="call_data_contract",
            user_term=SOURCE_DATA_CONTRACT_USER_TERM,
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            llm_draft=build_source_data_contract_draft(["colour"], ("colour", "size")),
            model_identifier="anthropic/test-model",
            model_version="1",
            provider="anthropic",
            composer_skill_hash="0" * 64,
        )
    ).event

    killed = _uploaded_source_contract_state(str(csv_path), required_fields=current_fields)
    await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources={} if remove_source else killed["sources"],
            nodes=killed["nodes"],
            metadata_={"name": "Data contract route test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )

    events = await service.list_interpretation_events(session_id, status="all")
    assert [row.choice for row in events] == [InterpretationChoice.SUPERSEDED]
    assert await service.list_interpretation_events(session_id, status="pending") == []

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event.id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "interpretation_superseded"


@pytest.mark.asyncio
async def test_prompt_draft_remains_readable_and_ordinary_user_can_approve_it(test_client: TestClient) -> None:
    """Visibility is preserved through authenticated acceptance and readback."""
    draft = "Read {{ row.html }} and return JSON."
    seeded = await _seed_session_with_pending_event(
        test_client,
        node=_prompt_template_review_node(),
        user_term="llm_prompt_template:identify_colour",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft=draft,
    )
    session_id = seeded["session_id"]
    event_id = str(seeded["event"].id)
    pending_response = await _get(test_client, f"/api/sessions/{session_id}/interpretations?status=pending")
    assert pending_response.status_code == 200, pending_response.text
    pending = next(event for event in pending_response.json()["events"] if event["id"] == event_id)
    assert pending["llm_draft"] == draft
    assert pending["choice"] == "pending"
    assert pending["accepted_value"] is None
    assert pending["resolved_at"] is None
    snapshot = await _snapshot(test_client, session_id, seeded["event"].id)
    assert snapshot["authored_surface"]["prompt_template"] == draft

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": snapshot["anchor"]},
    )
    assert response.status_code == 200, response.text
    accepted = response.json()["event"]
    assert accepted["choice"] == "accepted_as_drafted"
    assert accepted["accepted_value"] == draft
    assert accepted["resolved_at"] is not None
    assert accepted["approved_prompt_artifact_hash"] is not None

    service: SessionServiceImpl = test_client.app.state.session_service
    persisted = await service.get_current_state(session_id)
    assert persisted is not None
    node = next(node for node in persisted.nodes if node["id"] == "identify_colour")
    assert node["options"]["prompt_template"] == draft
    assert node["options"]["approved_prompt_artifact_hash"] == accepted["approved_prompt_artifact_hash"]
    requirement = node["options"][INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["status"] == "resolved"
    assert requirement["event_id"] == event_id
    assert requirement["accepted_value"] == draft
    resolved_response = await _get(test_client, f"/api/sessions/{session_id}/interpretations?status=all")
    assert resolved_response.status_code == 200, resolved_response.text
    resolved = next(event for event in resolved_response.json()["events"] if event["id"] == event_id)
    assert resolved["llm_draft"] == draft
    assert resolved["accepted_value"] == draft
    assert resolved["approved_prompt_artifact_hash"] == accepted["approved_prompt_artifact_hash"]


@pytest.mark.asyncio
async def test_resolve_prompt_template_amended_returns_422(test_client: TestClient) -> None:
    seeded = await _seed_session_with_pending_event(
        test_client,
        node=_prompt_template_review_node(),
        user_term="llm_prompt_template:identify_colour",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft="Read {{ row.html }} and return JSON.",
    )

    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended", "amended_value": "Read row HTML and return CSV."},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "interpretation_resolution_unsupported"


# --------------------------------------------------------------------------- #
# Prompt review cards bind the approval to the snapshot the user was shown
# --------------------------------------------------------------------------- #


_REVIEWED_PROMPT = "Read {{ row.html }} and return JSON."


def _system_prompt_review_node(system_prompt: str, *, node_id: str = "identify_colour") -> dict[str, Any]:
    """An inline single-prompt LLM node whose review surface includes a system prompt."""
    options = _options_with_default_prompt_template_review(
        node_id=node_id,
        plugin="llm",
        options={"prompt_template": _REVIEWED_PROMPT, "system_prompt": system_prompt},
    )
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="out",
                on_error="quarantine",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Phase 5b Routes Test", description=""),
        version=1,
    ).to_dict()["nodes"][0]


async def _seed_system_prompt_review(test_client: TestClient, system_prompt: str) -> dict[str, Any]:
    node = _system_prompt_review_node(system_prompt)
    return await _seed_session_with_pending_event(
        test_client,
        node=node,
        user_term="llm_prompt_template:identify_colour",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft=_review_draft(node),
    )


def _review_draft(node: dict[str, Any]) -> str:
    draft = prompt_review_draft_from_options(node["options"])
    assert draft is not None
    return draft


async def _resurface_with_system_prompt(test_client: TestClient, session_id: UUID, system_prompt: str) -> Any:
    """Another tab's turn: the system prompt changes and the card is surfaced again."""
    service: SessionServiceImpl = test_client.app.state.session_service
    node = _system_prompt_review_node(system_prompt)
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[node],
            metadata_={"name": "Phase 5b Routes Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    return (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=node["id"],
            tool_call_id="call_43",
            user_term="llm_prompt_template:identify_colour",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=_review_draft(node),
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event


async def _snapshot(test_client: TestClient, session_id: UUID, event_id: UUID) -> dict[str, Any]:
    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations/{event_id}/prompt")
    assert response.status_code == 200, response.text
    payload: dict[str, Any] = response.json()
    return payload


async def _write_surface(test_client: TestClient, session_id: UUID) -> tuple[Any, ...]:
    """Everything a resolve could write: events, the state head, approval rows."""
    service: SessionServiceImpl = test_client.app.state.session_service
    events = await service.list_interpretation_events(session_id, status="all")
    current = await service.get_current_state(session_id)
    assert current is not None
    with test_client.app.state.phase3_engine.connect() as conn:
        approvals = conn.execute(
            select(prompt_file_approvals_table).where(prompt_file_approvals_table.c.session_id == str(session_id))
        ).all()
    return (
        tuple((event.id, event.choice, event.accepted_value, event.resolved_at) for event in events),
        current.id,
        current.version,
        tuple(approvals),
    )


@pytest.mark.asyncio
async def test_prompt_snapshot_serves_inline_review_surface_with_anchor(test_client: TestClient) -> None:
    """An inline prompt card has a stored snapshot too, so its anchor can be echoed."""
    seeded = await _seed_system_prompt_review(test_client, "System prompt A")
    snapshot = await _snapshot(test_client, seeded["session_id"], seeded["event"].id)
    assert snapshot["authored_surface"] == {"prompt_template": _REVIEWED_PROMPT, "system_prompt": "System prompt A"}
    assert snapshot["bindings"] == []
    assert snapshot["is_live_review"] is True
    assert isinstance(snapshot["anchor"], str)
    assert len(snapshot["anchor"]) == 64


@pytest.mark.asyncio
async def test_prompt_snapshot_serves_structured_card_parts_skeleton_without_values(test_client: TestClient) -> None:
    """GET .../prompt carries the frozen slot skeleton the card renders from."""
    from tests.unit.web.sessions.test_interpretation_events_service import _vague_term_and_prompt_template_node

    seeded = await _seed_session_with_pending_event(
        test_client,
        node=_vague_term_and_prompt_template_node(vague_draft="Innovative and creative"),
        user_term="llm_prompt_template:llm_transform_1",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft="Rate pending interpretation this is.",
    )
    snapshot = await _snapshot(test_client, seeded["session_id"], seeded["event"].id)
    surface = snapshot["authored_surface"]
    assert surface["prompt_template_parts"] == [
        {"kind": "text", "text": "Rate "},
        {"kind": "interpretation_ref", "requirement_id": "cool"},
        {"kind": "text", "text": " this is."},
    ]
    assert surface["interpretation_requirements"] == [{"id": "cool", "event_id": None, "user_term": "cool"}]
    assert "Innovative and creative" not in repr(surface["prompt_template_parts"]) + repr(surface["interpretation_requirements"])


@pytest.mark.asyncio
async def test_prompt_review_resolve_with_another_cards_anchor_is_refused_and_writes_nothing(
    test_client: TestClient,
) -> None:
    """Two tabs: tab A holds card E1's snapshot, tab B changes the system prompt.

    Tab A approves the newly surfaced card E2 while still having shown E1's
    system prompt. The anchor it echoes is E1's, so the server must refuse
    and leave every row as it was. Approving with E2's own anchor then works.
    """
    seeded = await _seed_system_prompt_review(test_client, "System prompt A")
    session_id = seeded["session_id"]
    first_event = seeded["event"]
    shown_anchor = (await _snapshot(test_client, session_id, first_event.id))["anchor"]

    second_event = await _resurface_with_system_prompt(test_client, session_id, "System prompt B")
    assert second_event.id != first_event.id
    current_snapshot = await _snapshot(test_client, session_id, second_event.id)
    assert current_snapshot["authored_surface"]["system_prompt"] == "System prompt B"
    assert current_snapshot["anchor"] != shown_anchor

    before = await _write_surface(test_client, session_id)
    stale = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{second_event.id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": shown_anchor},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "prompt_review_stale"
    assert await _write_surface(test_client, session_id) == before
    pending_ids = {
        event.id for event in await test_client.app.state.session_service.list_interpretation_events(session_id, status="pending")
    }
    assert second_event.id in pending_ids

    approved = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{second_event.id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": current_snapshot["anchor"]},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["event"]["choice"] == "accepted_as_drafted"
    approved_node = next(node for node in approved.json()["new_state"]["nodes"] if node["id"] == "identify_colour")
    assert approved_node["options"]["system_prompt"] == "System prompt B"


@pytest.mark.asyncio
async def test_prompt_review_resolve_without_anchor_is_refused_and_writes_nothing(test_client: TestClient) -> None:
    seeded = await _seed_system_prompt_review(test_client, "System prompt A")
    session_id = seeded["session_id"]
    before = await _write_surface(test_client, session_id)

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "prompt_review_anchor_required"
    assert await _write_surface(test_client, session_id) == before


@pytest.mark.asyncio
async def test_prompt_review_resolve_without_stored_snapshot_is_refused_and_writes_nothing(test_client: TestClient) -> None:
    """An event surfaced before snapshots were stored cannot be approved blind."""
    seeded = await _seed_system_prompt_review(test_client, "System prompt A")
    session_id = seeded["session_id"]
    anchor = (await _snapshot(test_client, session_id, seeded["event"].id))["anchor"]
    with test_client.app.state.phase3_engine.begin() as conn:
        conn.execute(prompt_review_snapshots_table.delete().where(prompt_review_snapshots_table.c.event_id == str(seeded["event"].id)))
    before = await _write_surface(test_client, session_id)

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": anchor},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "prompt_review_snapshot_missing"
    assert await _write_surface(test_client, session_id) == before


@pytest.mark.asyncio
async def test_vague_term_resolve_needs_no_anchor_and_refuses_one(test_client: TestClient) -> None:
    """Other kinds have no snapshot, so an echoed anchor would bind nothing."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    url = f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve"
    before = await _write_surface(test_client, session_id)

    with_anchor = await _post(test_client, url, json={"choice": "accepted_as_drafted", "reviewed_anchor": "a" * 64})
    assert with_anchor.status_code == 422, with_anchor.text
    assert with_anchor.json()["detail"]["code"] == "interpretation_review_anchor_unexpected"
    assert await _write_surface(test_client, session_id) == before

    without_anchor = await _post(test_client, url, json={"choice": "accepted_as_drafted"})
    assert without_anchor.status_code == 200, without_anchor.text
    assert without_anchor.json()["event"]["choice"] == "accepted_as_drafted"


@pytest.mark.parametrize("anchor", ["A" * 64, "a" * 63, "a" * 65, "g" * 64, ""])
@pytest.mark.asyncio
async def test_resolve_rejects_malformed_reviewed_anchor_at_schema(test_client: TestClient, anchor: str) -> None:
    seeded = await _seed_system_prompt_review(test_client, "System prompt A")
    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted", "reviewed_anchor": anchor},
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_resolve_invented_source_amended_returns_422(test_client: TestClient) -> None:
    seeded = await _seed_session_with_source_pending_event(test_client)

    response = await _post(
        test_client,
        f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended", "amended_value": "https://dta.gov.au"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "interpretation_resolution_unsupported"


# --------------------------------------------------------------------------- #
# GET /interpretations status filter
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_09_list_status_pending_returns_only_pending_events(
    test_client: TestClient,
) -> None:
    """Spec test 9: status=pending ⇒ only choice='pending' rows."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]

    # Add an unrelated review site, surface its pending event, then resolve the
    # first. Re-surfacing the same site is now content-identity idempotent and
    # correctly returns the original event rather than creating a duplicate.
    service: SessionServiceImpl = test_client.app.state.session_service
    second_node = _llm_node(node_id="llm_transform_2", user_term="warm")
    state_with_second_site = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources=seeded["state"].sources,
            nodes=[*(seeded["state"].nodes or ()), second_node],
            edges=seeded["state"].edges,
            outputs=seeded["state"].outputs,
            metadata_=seeded["state"].metadata_,
            is_valid=True,
        ),
        provenance="tool_call",
    )
    second = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state_with_second_site.id,
            affected_node_id="llm_transform_2",
            tool_call_id="call_43",
            user_term="warm",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Second draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations?status=pending")
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert len(events) == 1
    assert events[0]["id"] == str(second.id)
    assert events[0]["choice"] == "pending"
    assert events[0]["kind"] == "vague_term"


@pytest.mark.asyncio
async def test_10_list_status_all_returns_every_event(test_client: TestClient) -> None:
    """Spec test 10: status=all ⇒ every row including resolved."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations?status=all")
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert len(events) == 1
    assert events[0]["choice"] == "accepted_as_drafted"


# --------------------------------------------------------------------------- #
# IDOR regression
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_11_idor_post_resolve_on_other_users_session_returns_404(
    test_client: TestClient,
) -> None:
    """Spec test 11: alice cannot resolve bob's session-A event → 404, not 403."""
    seeded_bob = await _seed_session_with_pending_event(test_client, user_id="bob")
    response = await _post(
        test_client,
        f"/api/sessions/{seeded_bob['session_id']}/interpretations/{seeded_bob['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_12_idor_get_list_on_other_users_session_returns_404(
    test_client: TestClient,
) -> None:
    """Spec test 12: alice cannot list bob's session interpretations → 404."""
    seeded_bob = await _seed_session_with_pending_event(test_client, user_id="bob")
    response = await _get(
        test_client,
        f"/api/sessions/{seeded_bob['session_id']}/interpretations?status=all",
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_13_idor_f7_cross_session_event_id_returns_404(
    test_client: TestClient,
) -> None:
    """Spec test 13: alice's session-A path + bob's session-B event_id → 404.

    Verifies that ``resolve_interpretation_event`` filters on BOTH
    ``id = :event_id AND session_id = :session_id``, not on event_id alone.
    Even though alice owns session-A, she cannot reach bob's session-B
    event by smuggling its event_id through session-A's path.
    """
    seeded_alice = await _seed_session_with_pending_event(test_client, user_id="alice")
    seeded_bob = await _seed_session_with_pending_event(test_client, user_id="bob")

    response = await _post(
        test_client,
        f"/api/sessions/{seeded_alice['session_id']}/interpretations/{seeded_bob['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 404, response.text

    # Bob's event must remain pending (no cross-session mutation).
    service: SessionServiceImpl = test_client.app.state.session_service
    bob_events = await service.list_interpretation_events(seeded_bob["session_id"], status="all")
    assert len(bob_events) == 1
    assert bob_events[0].choice is InterpretationChoice.PENDING


# --------------------------------------------------------------------------- #
# Opt-out summary route (F-22)
# --------------------------------------------------------------------------- #


def _insert_auto_event(
    test_client: TestClient,
    *,
    session_id: UUID,
    source: InterpretationSource,
    created_at: datetime | None = None,
    actor: str = "system:test",
) -> str:
    """Direct-insert an auto-interpreted row matching schema invariants.

    Mirrors the row shapes that ``record_session_interpretation_opt_out`` and
    ``record_auto_interpreted_no_surfaces_event`` produce, so the inserts
    satisfy ``ck_interpretation_events_opt_out_shape``,
    ``ck_interpretation_events_no_surfaces_shape``, and
    ``ck_interpretation_events_resolved_at_status``.

    Bypasses the service-level writers (which require a real compose-loop
    actor and active session lock semantics) and inserts the canonical row
    shape directly.  The route under test reads via the standard
    ``list_interpretation_events`` path and projects whatever the schema
    permitted in.
    """
    from sqlalchemy import insert

    from elspeth.web.sessions.models import interpretation_events_table

    now = created_at or datetime.now(UTC)
    if source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT:
        # All nine surface/provenance fields NULL per
        # ck_interpretation_events_opt_out_shape; choice=opted_out;
        # resolved_at == created_at (row born resolved).
        provenance: dict[str, Any] = {
            "kind": None,
            "model_identifier": None,
            "model_version": None,
            "provider": None,
            "composer_skill_hash": None,
        }
    elif source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES:
        # Surface fields NULL, provenance fields NOT NULL per
        # ck_interpretation_events_no_surfaces_shape; choice=opted_out
        # (rate cap is the resolution); resolved_at == created_at.
        provenance = {
            "kind": InterpretationKind.VAGUE_TERM.value,
            "model_identifier": "anthropic/claude-opus-4-7",
            "model_version": "2026-05-01",
            "provider": "anthropic",
            "composer_skill_hash": "0" * 64,
        }
    else:
        raise AssertionError(f"_insert_auto_event only supports auto_* sources; got {source!r}")

    event_id = str(uuid4())
    with test_client.app.state.phase3_engine.begin() as conn:
        conn.execute(
            insert(interpretation_events_table).values(
                id=event_id,
                session_id=str(session_id),
                composition_state_id=None,
                affected_node_id=None,
                tool_call_id=f"call_capped_{uuid4()}" if source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES else None,
                user_term=None,
                llm_draft=None,
                accepted_value=None,
                choice=InterpretationChoice.OPTED_OUT.value,
                created_at=now,
                resolved_at=now,
                actor=actor,
                arguments_hash=None,
                hash_domain_version=None,
                interpretation_source=source.value,
                surface_origin=None,
                runtime_model_identifier_at_resolve=None,
                runtime_model_version_at_resolve=None,
                approved_prompt_artifact_hash=None,
                **provenance,
            )
        )
    return event_id


@pytest.mark.asyncio
async def test_18_opt_out_summary_returns_both_auto_sources_ordered_by_created_at(
    test_client: TestClient,
) -> None:
    """F-22 spec test 18: both auto_interpreted_* sources, oldest-first."""
    session_id = uuid4()
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(session_id), user_id="alice")

    older = datetime(2026, 5, 17, 10, 0, 0, tzinfo=UTC)
    newer = datetime(2026, 5, 17, 12, 0, 0, tzinfo=UTC)
    _insert_auto_event(
        test_client,
        session_id=session_id,
        source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
        created_at=older,
    )
    _insert_auto_event(
        test_client,
        session_id=session_id,
        source=InterpretationSource.AUTO_INTERPRETED_NO_SURFACES,
        created_at=newer,
    )

    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations/opt_out_summary")
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert len(events) == 2
    assert events[0]["interpretation_source"] == "auto_interpreted_opt_out"
    assert events[1]["interpretation_source"] == "auto_interpreted_no_surfaces"
    assert response.json()["omitted_ids"] == []

    damaged = _insert_auto_event(test_client, session_id=session_id, source=InterpretationSource.AUTO_INTERPRETED_NO_SURFACES, actor="")
    for suffix in ("?status=all", "/opt_out_summary"):
        display = await _get(test_client, f"/api/sessions/{session_id}/interpretations{suffix}")
        assert display.status_code == 200
        assert display.json()["omitted_ids"] == [damaged]
        assert display.json()["events"] == events


@pytest.mark.asyncio
async def test_19_opt_out_summary_excludes_user_approved_rows(test_client: TestClient) -> None:
    """F-22 spec test 19: user_approved rows are not in the summary."""
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]

    # Resolve the seeded event (now choice=accepted_as_drafted, source=user_approved).
    await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    # Also add an auto_interpreted_no_surfaces row.
    _insert_auto_event(
        test_client,
        session_id=session_id,
        source=InterpretationSource.AUTO_INTERPRETED_NO_SURFACES,
    )

    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations/opt_out_summary")
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert len(events) == 1
    assert events[0]["interpretation_source"] == "auto_interpreted_no_surfaces"


@pytest.mark.asyncio
async def test_20_idor_opt_out_summary_on_other_users_session_returns_404(
    test_client: TestClient,
) -> None:
    """F-22 spec test 20: alice cannot read bob's opt-out summary → 404."""
    session_id = uuid4()
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(session_id), user_id="bob")
    _insert_auto_event(
        test_client,
        session_id=session_id,
        source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
    )

    response = await _get(test_client, f"/api/sessions/{session_id}/interpretations/opt_out_summary")
    assert response.status_code == 404, response.text


# --------------------------------------------------------------------------- #
# A stored decision review whose term this release does not register
# --------------------------------------------------------------------------- #


async def _seed_earlier_release_review(test_client: TestClient, *, keep_row_in_head: bool = True) -> dict[str, Any]:
    """Store the state an earlier release wrote, and the pending event surfaced for its row.

    ``keep_row_in_head=False`` stores the head without the row, so only the
    pending event still names the unregistered term.
    """
    sid = uuid4()
    service: SessionServiceImpl = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id="alice")
    data = earlier_release_state_dict()
    if not keep_row_in_head:
        del data["nodes"][0]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    state = await _save_composition_state(
        service,
        sid,
        CompositionStateData(
            sources=data["sources"],
            nodes=data["nodes"],
            edges=data["edges"],
            outputs=data["outputs"],
            metadata_=data["metadata"],
            is_valid=False,
        ),
        provenance="tool_call",
    )
    event_id = _insert_pending_event(
        test_client,
        session_id=sid,
        state_id=state.id,
        node_id=EARLIER_RELEASE_NODE_ID,
        user_term=EARLIER_RELEASE_USER_TERM,
        kind=InterpretationKind.PIPELINE_DECISION,
        draft=earlier_release_row()["draft"],
    )
    return {"session_id": sid, "state": state, "event_id": event_id}


def _insert_pending_event(
    test_client: TestClient,
    *,
    session_id: UUID,
    state_id: UUID,
    node_id: str,
    user_term: str,
    kind: InterpretationKind,
    draft: str,
) -> UUID:
    event_id = uuid4()
    with test_client.app.state.phase3_engine.begin() as conn:
        conn.execute(
            insert(interpretation_events_table).values(
                id=str(event_id),
                session_id=str(session_id),
                composition_state_id=str(state_id),
                affected_node_id=node_id,
                tool_call_id=f"call_{user_term}",
                user_term=user_term,
                kind=kind.value,
                llm_draft=draft,
                accepted_value=None,
                choice=InterpretationChoice.PENDING.value,
                created_at=datetime.now(UTC),
                resolved_at=None,
                actor="composer-llm",
                model_identifier="anthropic/claude-opus-4-7",
                model_version="2026-05-01",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                arguments_hash=None,
                hash_domain_version=None,
                interpretation_source=InterpretationSource.USER_APPROVED.value,
                surface_origin="composer_llm",
                runtime_model_identifier_at_resolve=None,
                runtime_model_version_at_resolve=None,
                approved_prompt_artifact_hash=None,
            )
        )
    return event_id


def _install_production_refusal_handler(test_client: TestClient, tmp_path: Path) -> None:
    """Answer the typed refusal with the handler ``create_app`` registers, behind its request-id middleware."""
    settings: WebSettings = test_client.app.state.settings
    production = create_app(
        settings.model_copy(update={"data_dir": tmp_path / "handler-owner", "composer_boot_probe_enabled": False}),
        process_watchdog_factory=OwnedTestProcessWatchdog,
    )
    with ExitStack() as cleanup:
        cleanup.callback(production.state.readiness_probe_runner.close)
        cleanup.callback(production.state._session_engine_finalizer)
        cleanup.callback(production.state._auth_audit_finalizer)
        handler = production.exception_handlers[InconsistentSessionDataError]
    test_client.app.add_exception_handler(InconsistentSessionDataError, handler)
    test_client.app.add_middleware(RequestIdMiddleware)


def _state_ids(test_client: TestClient, session_id: UUID) -> list[str]:
    with test_client.app.state.phase3_engine.connect() as conn:
        return [
            row.id
            for row in conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.session_id == str(session_id)))
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolution",
    [
        pytest.param({"choice": "accepted_as_drafted"}, id="accept"),
        # An amendment of a decision review is otherwise refused as an
        # unsupported choice; the earlier-release refusal comes first.
        pytest.param({"choice": "amended", "amended_value": "Keep the shield."}, id="amend"),
    ],
)
async def test_resolving_an_earlier_release_review_answers_the_earlier_release_409(
    test_client: TestClient, tmp_path: Path, resolution: dict[str, str]
) -> None:
    # The row and event are the shape an earlier release wrote; this release
    # cannot resolve them, so the session is refused as an earlier release's.
    _install_production_refusal_handler(test_client, tmp_path)
    seeded = await _seed_earlier_release_review(test_client)
    session_id = seeded["session_id"]
    states_before = _state_ids(test_client, session_id)

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{seeded['event_id']}/resolve",
        json=resolution,
    )

    assert response.status_code == 409, response.text
    body = response.json()
    request_id = body["detail"].pop("request_id")
    assert type(request_id) is str and request_id
    assert body == {"detail": EARLIER_RELEASE_PUBLIC_DETAIL}
    service: SessionServiceImpl = test_client.app.state.session_service
    (event,) = await service.list_interpretation_events(session_id, status="all")
    assert event.choice is InterpretationChoice.PENDING
    assert _state_ids(test_client, session_id) == states_before


@pytest.mark.asyncio
async def test_resolving_another_review_on_an_earlier_release_head_answers_the_earlier_release_409(
    test_client: TestClient, tmp_path: Path
) -> None:
    # The card resolved here is an ordinary vague-term review; the head it
    # would patch and carry forward still holds the stored row an earlier
    # release wrote, so the resolve refuses the session the same way.
    _install_production_refusal_handler(test_client, tmp_path)
    seeded = await _seed_earlier_release_review(test_client)
    session_id = seeded["session_id"]
    vague_event_id = _insert_pending_event(
        test_client,
        session_id=session_id,
        state_id=seeded["state"].id,
        node_id="assess",
        user_term="cool",
        kind=InterpretationKind.VAGUE_TERM,
        draft="Innovative and creative",
    )
    states_before = _state_ids(test_client, session_id)

    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{vague_event_id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert type(body["detail"].pop("request_id")) is str
    assert body == {"detail": EARLIER_RELEASE_PUBLIC_DETAIL}
    assert _state_ids(test_client, session_id) == states_before


@pytest.mark.asyncio
async def test_resolving_an_ordinary_review_on_a_null_metadata_head(test_client: TestClient, tmp_path: Path) -> None:
    """A damaged graph cannot be used to settle a pending interpretation."""
    from tests.unit.web.sessions.test_routes import _install_stored_review_handlers

    _install_stored_review_handlers(test_client.app, tmp_path)
    seeded = await _seed_session_with_pending_event(test_client)
    session_id = seeded["session_id"]
    with test_client.app.state.phase3_engine.begin() as conn:
        conn.execute(
            update(composition_states_table).where(composition_states_table.c.id == str(seeded["state"].id)).values(metadata_=null())
        )
    states_before = _state_ids(test_client, session_id)
    service: SessionServiceImpl = test_client.app.state.session_service
    messages_before = await service.get_messages(session_id, limit=None)
    events_before = await service.list_interpretation_events(session_id, status="all")
    url = f"/api/sessions/{session_id}/interpretations/{seeded['event'].id}/resolve"
    resolution = {"choice": "accepted_as_drafted"}

    response = await _post(test_client, url, json=resolution)

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == {
        "code": "interpretation_audit_integrity_error",
        "message": "Interpretation resolution hit an audit-integrity anomaly.",
    }
    assert _state_ids(test_client, session_id) == states_before
    assert await service.get_messages(session_id, limit=None) == messages_before
    assert await service.list_interpretation_events(session_id, status="all") == events_before


@pytest.mark.asyncio
async def test_a_new_head_while_an_earlier_release_event_is_pending_is_refused_not_retired(test_client: TestClient) -> None:
    # The head is stored without the row, so only the dead-site sweep, which
    # reads the pending event, can meet the unregistered term. It refuses
    # instead of retiring the event as a dead site.
    seeded = await _seed_earlier_release_review(test_client, keep_row_in_head=False)
    session_id = seeded["session_id"]
    service: SessionServiceImpl = test_client.app.state.session_service
    data = earlier_release_state_dict()
    data["nodes"] = [node for node in data["nodes"] if node["id"] != EARLIER_RELEASE_NODE_ID]
    data["nodes"][0]["input"] = "rows"

    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        await _save_composition_state(
            service,
            session_id,
            CompositionStateData(
                sources=data["sources"],
                nodes=data["nodes"],
                edges=data["edges"],
                outputs=data["outputs"],
                metadata_=data["metadata"],
                is_valid=False,
            ),
            provenance="tool_call",
        )

    assert (raised.value.component_id, raised.value.user_term) == (EARLIER_RELEASE_NODE_ID, EARLIER_RELEASE_USER_TERM)
    (event,) = await service.list_interpretation_events(session_id, status="all")
    assert event.choice is InterpretationChoice.PENDING
    assert _state_ids(test_client, session_id) == [str(seeded["state"].id)]


@pytest.mark.asyncio
async def test_resolving_a_pending_event_without_a_term_fails_closed_as_corrupt(test_client: TestClient) -> None:
    # The schema requires a pending event's term. A row without one is
    # corrupt stored data, so the resolve fails closed instead of skipping the
    # earlier-release check and resolving it.
    seeded = await _seed_earlier_release_review(test_client)
    session_id = seeded["session_id"]
    states_before = _state_ids(test_client, session_id)
    raw = test_client.app.state.phase3_engine.raw_connection()
    try:
        cursor = raw.cursor()
        try:
            cursor.execute("PRAGMA ignore_check_constraints=ON")
            cursor.execute("UPDATE interpretation_events SET user_term = NULL WHERE id = ?", (str(seeded["event_id"]),))
            raw.commit()
            cursor.execute("PRAGMA ignore_check_constraints=OFF")
            raw.commit()
        finally:
            cursor.close()
    finally:
        raw.close()

    service: SessionServiceImpl = test_client.app.state.session_service

    # The route's event listing already refuses the row when it builds the
    # owned record; the resolve itself must refuse it too, not skip it.
    with pytest.raises(AuditIntegrityError, match="Invalid pending interpretation evidence") as failure:
        await _post(
            test_client,
            f"/api/sessions/{session_id}/interpretations/{seeded['event_id']}/resolve",
            json={"choice": "accepted_as_drafted"},
        )
    assert isinstance(failure.value.__cause__, ValueError)
    assert "violates row shape" in str(failure.value.__cause__)
    with pytest.raises(AuditIntegrityError, match="violates the row-shape contract"):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=seeded["event_id"],
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier="anthropic/claude-sonnet-4-7",
            runtime_model_version="2026-05-02",
        )

    with test_client.app.state.phase3_engine.connect() as conn:
        (choice,) = conn.execute(
            select(interpretation_events_table.c.choice).where(interpretation_events_table.c.id == str(seeded["event_id"]))
        ).one()
    assert choice == InterpretationChoice.PENDING.value
    assert _state_ids(test_client, session_id) == states_before
