from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.progress import ComposerProgressRegistry
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import _pending_interpretation_requirement
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composition_states_table, interpretation_events_table, sessions_table
from elspeth.web.sessions.routes import create_session_router
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, wire_test_pipeline_user_authority
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


def _make_app(
    tmp_path: Path,
    *,
    e2e_state_seed_enabled: bool = False,
    user_id: str = "alice",
) -> tuple[FastAPI, SessionServiceImpl]:
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    telemetry = build_sessions_telemetry()
    service = FencedSessionServiceHarness(
        engine,
        telemetry=telemetry,
        log=structlog.get_logger("test.e2e_state_seed"),
    )
    app = FastAPI()
    identity = UserIdentity(user_id=user_id, username=user_id)

    async def mock_user() -> UserIdentity:
        return identity

    app.dependency_overrides[get_current_user] = mock_user
    app.state.session_service = service
    app.state.session_engine = engine
    app.state.sessions_telemetry = telemetry
    app.state.settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        e2e_state_seed_enabled=e2e_state_seed_enabled,
    )
    wire_test_pipeline_user_authority(app, identity_id=user_id, engine=engine)
    app.state.composer_service = None
    app.state.rate_limiter = ComposerRateLimiter(limit=100)
    app.state.execution_service = None
    app.state.composer_progress_registry = ComposerProgressRegistry()
    app.state.scoped_secret_resolver = None
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    app.state.catalog_service = catalog
    app.state.operator_profile_registry = MagicMock(spec=OperatorProfileRegistry)
    app.state.plugin_snapshot_factory = lambda _user: snapshot
    app.include_router(create_session_router())
    return app, service


def _ready_readiness() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[])


def _valid_state(tmp_path: Path, *, session_id: str) -> CompositionState:
    blob_ref = "00000000-0000-4000-8000-000000000001"
    source_path = tmp_path / "blobs" / session_id / f"{blob_ref}_input.csv"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_text("id\n1\n")
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="out",
            options={"path": str(source_path), "blob_ref": blob_ref},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="out",
                plugin="csv",
                options={"path": "outputs/out.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="Seeded E2E", description="seeded by test route"),
        version=7,
    )


@pytest.mark.asyncio
async def test_e2e_state_seed_route_is_disabled_by_default(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Seed", "local")

    response = client.post(
        f"/api/sessions/{session.id}/state/e2e-seed",
        json={"state": _valid_state(tmp_path, session_id=str(session.id)).to_dict()},
    )

    assert response.status_code == 404
    assert await service.get_current_state(session.id) is None


@pytest.mark.asyncio
async def test_e2e_state_seed_route_disabled_rejects_before_body_validation(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Seed", "local")

    response = client.post(
        f"/api/sessions/{session.id}/state/e2e-seed",
        json={},
    )

    assert response.status_code == 404
    assert await service.get_current_state(session.id) is None


@pytest.mark.asyncio
async def test_e2e_state_seed_route_persists_canonical_state(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    client = TestClient(app)
    session = await service.create_session("alice", "Seed", "local")
    seeded = _valid_state(tmp_path, session_id=str(session.id))
    current_payload = seeded.to_dict()

    async def _pass_preflight(*_args, **_kwargs):
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    with patch("elspeth.web.sessions.routes._helpers._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(
            f"/api/sessions/{session.id}/state/e2e-seed",
            json={"state": current_payload},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == 1
    assert body["metadata"]["name"] == "Seeded E2E"
    assert "source" not in body
    assert set(body["sources"]) == {"source"}
    assert body["sources"]["source"]["plugin"] == "csv"
    assert body["outputs"][0]["name"] == "out"
    assert body["is_valid"] is True

    record = await service.get_current_state(session.id)
    assert record is not None
    assert record.version == 1
    assert state_from_record(record).to_dict() == {**current_payload, "version": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("include_current_sources", [False, True], ids=["singular-only", "mixed-singular-and-plural"])
async def test_e2e_state_seed_route_refuses_retired_source_root_without_publication(tmp_path: Path, include_current_sources: bool) -> None:
    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    client = TestClient(app)
    session = await service.create_session("alice", "Seed", "local")
    current_payload = _valid_state(tmp_path, session_id=str(session.id)).to_dict()
    payload = {**current_payload, "source": current_payload["sources"]["source"]}
    if not include_current_sources:
        del payload["sources"]

    with patch(
        "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
        return_value=ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness()),
    ) as preflight:
        response = client.post(f"/api/sessions/{session.id}/state/e2e-seed", json={"state": payload})

    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "Invalid composition state JSON"}
    preflight.assert_not_called()
    assert await service.get_current_state(session.id) is None
    assert await service.list_interpretation_events(session.id, status="all") == []
    with app.state.session_engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sessions_table)).scalar_one() == 1
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(interpretation_events_table)).scalar_one() == 0


@pytest.mark.asyncio
async def test_e2e_state_seed_route_surfaces_pending_review_cards(tmp_path: Path) -> None:
    """The Playwright seed endpoint produces executable Composer state, so
    it must uphold the same persisted-site/card invariant as YAML import."""
    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    client = TestClient(app)
    session = await service.create_session("alice", "Review seed", "local")
    base = _valid_state(tmp_path, session_id=str(session.id))
    seeded = CompositionState(
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="score",
                options=base.sources["source"].options,
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec(
                id="score",
                node_type="transform",
                plugin="llm",
                input="source",
                on_success="out",
                on_error="discard",
                options={
                    "model": "anthropic/claude-haiku-4.5",
                    "prompt_template": "Score {{ row.id }}",
                    "interpretation_requirements": [
                        _pending_interpretation_requirement(
                            requirement_id="prompt:score",
                            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                            user_term="llm_prompt_template:score",
                            draft="Score {{ row.id }}",
                        ),
                        _pending_interpretation_requirement(
                            requirement_id="model:score",
                            kind=InterpretationKind.LLM_MODEL_CHOICE,
                            user_term="llm_model_choice:score",
                            draft="anthropic/claude-haiku-4.5",
                        ),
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
        outputs=base.outputs,
        metadata=base.metadata,
        version=1,
    )

    async def _pass_preflight(*_args, **_kwargs):
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    with patch("elspeth.web.sessions.routes._helpers._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(
            f"/api/sessions/{session.id}/state/e2e-seed",
            json={"state": seeded.to_dict()},
        )

    assert response.status_code == 200, response.text
    events = await service.list_interpretation_events(session.id, status="pending")
    assert [(event.affected_node_id, event.user_term, event.kind) for event in events] == [
        ("score", "llm_prompt_template:score", InterpretationKind.LLM_PROMPT_TEMPLATE),
        ("score", "llm_model_choice:score", InterpretationKind.LLM_MODEL_CHOICE),
        ("score", PROMPT_SHIELD_USER_TERM, InterpretationKind.PIPELINE_DECISION),
    ]
    assert {str(event.composition_state_id) for event in events} == {response.json()["id"]}
    assert {event.surface_origin for event in events} == {InterpretationSurfaceOrigin.E2E_SEED}
    assert {event.composer_skill_hash for event in events} == {None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "user_term"),
    [
        pytest.param("source", "unknown-term-sentinel", id="source-unknown-term"),
        pytest.param("sink", "drop_raw_html_fields", id="sink-registered-term"),
    ],
)
async def test_e2e_state_seed_route_refuses_a_review_row_that_the_saved_pipeline_could_not_hold(
    tmp_path: Path, section: str, user_term: str
) -> None:
    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    client = TestClient(app)
    session = await service.create_session("alice", "Unusable review", "local")
    payload = _valid_state(tmp_path, session_id=str(session.id)).to_dict()
    options = payload["sources"]["source"]["options"] if section == "source" else payload["outputs"][0]["options"]
    options["interpretation_requirements"] = [
        _pending_interpretation_requirement(
            requirement_id="decision", kind=InterpretationKind.PIPELINE_DECISION, user_term=user_term, draft="Keep it."
        )
    ]

    async def _pass_preflight(*_args, **_kwargs):
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    with patch("elspeth.web.sessions.routes._helpers._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(f"/api/sessions/{session.id}/state/e2e-seed", json={"state": payload})

    assert response.status_code == 400, response.text
    assert response.json()["detail"].startswith("Source 'source'" if section == "source" else "Sink 'out'")
    assert "unknown-term-sentinel" not in response.json()["detail"]
    assert await service.get_current_state(session.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "missing_key"),
    [
        pytest.param({"version": 1}, "sources", id="missing-sections"),
        pytest.param(
            {"version": 1, "sources": {}, "nodes": [], "edges": [], "outputs": [], "metadata": {"name": "Missing description"}},
            "description",
            id="missing-metadata-field",
        ),
    ],
)
async def test_e2e_state_seed_route_rejects_invalid_state_json(tmp_path: Path, state: dict[str, object], missing_key: str) -> None:
    # Both failures look the same over HTTP. Check that the fixture reaches
    # its intended missing key rather than an earlier malformed section.
    with pytest.raises(CompositionRestoreError) as missing:
        CompositionState.from_dict(state)
    assert type(missing.value.__cause__) is KeyError
    assert missing.value.__cause__.args == (missing_key,)

    app, service = _make_app(tmp_path, e2e_state_seed_enabled=True)
    client = TestClient(app)
    session = await service.create_session("alice", "Seed", "local")

    response = client.post(
        f"/api/sessions/{session.id}/state/e2e-seed",
        json={"state": state},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid composition state JSON"
    assert await service.get_current_state(session.id) is None
