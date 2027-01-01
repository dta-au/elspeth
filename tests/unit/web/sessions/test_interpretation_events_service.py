"""Service-layer tests for Phase 5b interpretation-event methods.

Covers the four async service methods plus the private helper added in
Phase 5b Task 4:

* ``SessionServiceImpl.create_pending_interpretation_event``
* ``SessionServiceImpl.resolve_interpretation_event``
* ``SessionServiceImpl.list_interpretation_events``
* ``SessionServiceImpl.record_session_interpretation_opt_out``
* module-level ``_patch_llm_transform_prompt``

Test numbering mirrors the spec at
``docs/composer/ux-redesign-2026-05/18a-phase-5b-backend.md`` (Task 4 —
test shape, lines 1849-1894).

Fixture pattern mirrors ``test_composer_proposals.py`` — in-memory SQLite
engine via ``create_session_engine`` + ``initialize_session_schema``, with
``SessionServiceImpl`` constructed on top. Helper functions seed sessions
and composition states with LLM-transform nodes so the resolve path's
prompt-patch can land on real node JSON.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Connection, insert, literal, select, update
from sqlalchemy import event as engine_event
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_interpretation import (
    INTERPRETATION_HASH_DOMAIN_V2,
    InterpretationChoice,
    InterpretationEventRecord,
    InterpretationKind,
    InterpretationSource,
    InterpretationSurfaceOrigin,
)
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.prompt_artifact import approved_prompt_artifact_hash
from elspeth.web.audit_readiness.models import ReadinessRow
from elspeth.web.audit_readiness.service import ReadinessService
from elspeth.web.composer.interpretation_surfacing import _auto_surface_prompt_template_reviews_for_state
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationEntry,
    ValidationSummary,
)
from elspeth.web.composer.tools._common import _pending_interpretation_requirement
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    InterpretationReviewPending,
    _validate_model_choice_review,
    materialize_state_for_execution,
)
from elspeth.web.sessions import pending_interpretation
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.inline_blob_preflight import SessionInlineBlobSnapshot
from elspeth.web.sessions.interpretation_rows import PublishedInterpretations, interpretation_event_record_from_row
from elspeth.web.sessions.models import (
    blobs_table,
    composition_states_table,
    interpretation_events_table,
    prompt_review_snapshots_table,
    proposal_events_table,
    session_operation_fences_table,
    sessions_table,
)
from elspeth.web.sessions.pending_interpretation import _resolve_invented_source, _SessionPendingInterpretationPlanner
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateProvenance,
    CompositionStateRecord,
    CompositionValidationError,
    InterpretationDecisionValuesMissingError,
    InterpretationNodeMissingError,
    PendingInterpretationCreationResult,
)
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import (
    InterpretationPlaceholderConsumedError,
    SessionServiceImpl,
    _patch_llm_transform_prompt,
)
from elspeth.web.sessions.state_envelope import envelope_state_column
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from elspeth.web.shareable_reviews.service import _public_audit_readiness
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.prompt_review import reviewed_anchor_for, reviewed_anchor_kwargs
from tests.helpers.stage_entry import require_stage_entry
from tests.unit.web.audit_readiness.test_service import _OK, _ExecutionServiceDouble, _ScopedSecretResolverDouble
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    return eng


@pytest.fixture
def service(engine) -> SessionServiceImpl:
    instance = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    create_pending = instance.create_pending_interpretation_event

    async def _create_pending_with_test_lease(**kwargs: Any) -> PendingInterpretationCreationResult:
        """Keep legacy semantic cases focused while production callers pass authority explicitly."""
        if "session_operation_context" in kwargs:
            return await create_pending(**kwargs)
        async with _compose_operation(instance, kwargs["session_id"]) as context:
            return await create_pending(**kwargs, session_operation_context=context)

    instance.create_pending_interpretation_event = _create_pending_with_test_lease  # type: ignore[method-assign]
    return instance


def _insert_session(conn, session_id: str) -> None:
    ensure_test_identity(conn, identity_id="alice")
    created_at = datetime.now(UTC)
    conn.execute(
        insert(sessions_table).values(
            id=session_id,
            user_id="alice",
            auth_provider_type="local",
            title="Phase 5b Task 4 Test",
            created_at=created_at,
            updated_at=created_at,
        )
    )
    conn.execute(
        insert(session_operation_fences_table).values(
            session_id=session_id,
            operation_id=f"create-{session_id}",
            lease_token=f"create-token-{session_id}",
            operation_kind=SessionOperationKind.CREATE.value,
            owner_instance_id="interpretation-events-test-owner",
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


@asynccontextmanager
async def _compose_operation(
    service: SessionServiceImpl,
    session_id: UUID,
    operation_kind: SessionOperationKind = SessionOperationKind.COMPOSE,
) -> AsyncIterator[SessionOperationContext]:
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=operation_kind,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        yield context
    finally:
        await service._run_sync(service.session_operation_authority.release, context)


def _llm_node(
    *,
    node_id: str = "llm_transform_1",
    user_term: str = "cool",
    prompt_template: str | None = None,
) -> dict:
    """Return a production-serialized LLM transform node carrying a placeholder.

    Shape note: ``prompt_template`` lives inside ``options`` because that is
    the field ``_patch_llm_transform_prompt`` reads (mirroring
    ``NodeSpec.options["prompt_template"]``). The returned dict comes from
    ``CompositionState.to_dict()`` so resolve tests use the same
    ``node_type``/``plugin`` discriminator that production composer state
    emits. Earlier fixture iterations used a private ``kind`` field and let
    production break while unit tests stayed green.
    """
    if prompt_template is None:
        prompt_template = f"Rate how {{{{interpretation:{user_term}}}}} this is."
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
                options={"prompt_template": prompt_template},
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _structured_llm_node(
    *,
    node_id: str = "llm_transform_1",
    user_term: str = "cool",
    draft: str = "A draft of cool",
) -> dict:
    """Return a production-serialized LLM transform with structured pending interpretation state."""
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
                options={
                    "prompt_template": "Rate pending interpretation this is.",
                    PROMPT_TEMPLATE_PARTS_KEY: [
                        {"kind": "text", "text": "Rate "},
                        {"kind": "interpretation_ref", "requirement_id": user_term},
                        {"kind": "text", "text": " this is."},
                    ],
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        _pending_interpretation_requirement(
                            requirement_id=user_term, kind=InterpretationKind.VAGUE_TERM, user_term=user_term, draft=draft
                        )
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _vague_term_and_prompt_template_node(
    *,
    node_id: str = "llm_transform_1",
    vague_term: str = "cool",
    vague_draft: str = "A draft of cool",
) -> dict:
    """Structured LLM node carrying BOTH a pending vague_term slot AND a pending
    whole-prompt llm_prompt_template review — the real Turn-2b shape the composer
    stages when the prompt text references a vague term.

    Reproduces the cross-review dependency behind elspeth-e51216d305: resolving
    the vague_term rewrites the rendered ``prompt_template`` while the
    prompt-template review's ``llm_draft`` stays frozen at the surfacing render.
    The prompt-template review approves the prompt SKELETON (text + slot ids),
    which is invariant under vague-term resolution, so it must still resolve.
    """
    rendered = "Rate pending interpretation this is."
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
                options={
                    "prompt_template": rendered,
                    PROMPT_TEMPLATE_PARTS_KEY: [
                        {"kind": "text", "text": "Rate "},
                        {"kind": "interpretation_ref", "requirement_id": vague_term},
                        {"kind": "text", "text": " this is."},
                    ],
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        _pending_interpretation_requirement(
                            requirement_id=vague_term, kind=InterpretationKind.VAGUE_TERM, user_term=vague_term, draft=vague_draft
                        ),
                        {
                            "id": "prompt_template_review",
                            "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                            "user_term": f"llm_prompt_template:{node_id}",
                            "status": "pending",
                            "draft": rendered,
                            "event_id": None,
                            "accepted_value": None,
                            "accepted_artifact_hash": None,
                            "resolved_prompt_template_hash": None,
                        },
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _prompt_template_review_node(*, node_id: str = "identify_colour") -> dict:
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _pipeline_decision_review_node(*, node_id: str = "drop_raw_html") -> dict:
    state = CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="field_mapper",
                input="scored_rows",
                on_success="clean_rows",
                on_error="quarantine",
                options={
                    "mapping": {
                        "url": "url",
                        "agency": "agency",
                        "primary_colours": "primary_colours",
                    },
                    "select_only": True,
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "drop_raw_html_review",
                            "kind": InterpretationKind.PIPELINE_DECISION.value,
                            "user_term": "drop_raw_html_fields",
                            "status": "pending",
                            "draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _web_scrape_node(
    *,
    content_field: str = "content",
    fingerprint_field: str = "content_fingerprint",
) -> dict:
    state = CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="fetch_pages",
                node_type="transform",
                plugin="web_scrape",
                input="rows",
                on_success="scored_rows",
                on_error="stop",
                options={
                    "url_field": "url",
                    "content_field": content_field,
                    "fingerprint_field": fingerprint_field,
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


def _llm_generated_source(*, content_hash: str = "0" * 64, with_authoring: bool = True) -> dict:
    options = {
        "path": "/tmp/generated.csv",
        INTERPRETATION_REQUIREMENTS_KEY: [
            {
                "id": "source_review",
                "kind": InterpretationKind.INVENTED_SOURCE.value,
                "user_term": "inline_source_url_list",
                "status": "pending",
                "draft": "https://example.gov.au",
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            }
        ],
    }
    if with_authoring:
        options[SOURCE_AUTHORING_KEY] = {
            "modality": CreationModality.LLM_GENERATED.value,
            "content_hash": content_hash,
            "review_event_id": None,
            "resolved_kind": None,
        }
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options=options,
            on_validation_failure="quarantine",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    source = state.to_dict()["sources"]["source"]
    assert source is not None
    return source


async def _seed_state_with_llm_node(
    service: SessionServiceImpl,
    *,
    session_id: UUID,
    node: dict | None = None,
) -> CompositionStateRecord:
    """Create a session row and one composition_states row containing an LLM node."""
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    node = node if node is not None else _llm_node()
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[node],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    return state


async def _seed_state_with_source(
    service: SessionServiceImpl,
    *,
    session_id: UUID,
    source: dict | None = None,
    nodes: Sequence[Mapping[str, object]] | None = (),
) -> CompositionStateRecord:
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    source = source if source is not None else _llm_generated_source()
    return await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=source,
            nodes=nodes,
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )


async def _create_prompt_template_interpretation_event(
    service: SessionServiceImpl,
    *,
    session_id: UUID | None = None,
) -> tuple[UUID, CompositionStateRecord, InterpretationEventRecord]:
    sid = session_id or uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=sid,
        node=_prompt_template_review_node(),
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=sid,
            composition_state_id=state.id,
            affected_node_id="identify_colour",
            tool_call_id="call_prompt_template",
            user_term="llm_prompt_template:identify_colour",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft="Read {{ row.html }} and return JSON.",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    return sid, state, event


# --------------------------------------------------------------------------- #
# create_pending_interpretation_event
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_state_commit_supersedes_pending_card_when_node_is_removed(service) -> None:
    """The supersession sweep is kind-general: a prompt-template card whose
    affected node a later commit deletes has a dead site (no surfacing path
    remains to reconcile it), so the commit retires it as SUPERSEDED in the
    same transaction (elspeth-d73139155a / elspeth-dbc39dd367)."""
    sid, _state, event = await _create_prompt_template_interpretation_event(service)
    assert event.choice is InterpretationChoice.PENDING

    await service.save_composition_state(
        sid,
        CompositionStateData(
            nodes=[],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    events = await service.list_interpretation_events(sid, status="all")
    assert [row.choice for row in events] == [InterpretationChoice.SUPERSEDED]
    assert events[0].resolved_at is not None
    assert await service.list_interpretation_events(sid, status="pending") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_kind", [SessionOperationKind.COMPOSE, SessionOperationKind.PROPOSAL])
async def test_01_create_pending_interpretation_event_inserts_row(service, operation_kind: SessionOperationKind) -> None:
    """Spec test 1: pending row inserted with all required fields."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    async with _compose_operation(service, session_id, operation_kind) as context:
        event = (
            await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="llm_transform_1",
                tool_call_id="call_42",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="A draft definition of cool",
                model_identifier="anthropic/claude-opus-4-7",
                model_version="2026-05-01",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event

    assert event.choice is InterpretationChoice.PENDING
    assert event.interpretation_source is InterpretationSource.USER_APPROVED
    assert event.user_term == "cool"
    assert event.llm_draft == "A draft definition of cool"
    assert event.accepted_value is None
    assert event.arguments_hash is None
    assert event.hash_domain_version is None
    assert event.resolved_at is None
    assert event.session_id == session_id
    assert event.composition_state_id == state.id
    assert event.affected_node_id == "llm_transform_1"
    assert event.tool_call_id == "call_42"
    assert event.kind is InterpretationKind.VAGUE_TERM
    assert event.model_identifier == "anthropic/claude-opus-4-7"
    assert event.model_version == "2026-05-01"
    assert event.provider == "anthropic"
    assert event.composer_skill_hash == "a" * 64

    # Spot-check the DB row directly.
    with service._engine.begin() as conn:
        row = conn.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == str(event.id))).one()
    assert row.choice == "pending"
    assert row.interpretation_source == "user_approved"
    assert row.user_term == "cool"
    assert row.kind == "vague_term"
    assert row.accepted_value is None
    assert row.resolved_at is None


@pytest.mark.asyncio
async def test_02_create_pending_rejects_unknown_node_id(service) -> None:
    """Spec test 2: writer-boundary validation on affected_node_id.

    Per the ``engine-patterns-reference`` skill §Offensive Programming
    Examples, the writer must detect that
    affected_node_id is not present in composition_states.nodes BEFORE any
    DB write, raising ValueError. The interpretation_events table must be
    empty after the raise (transaction rolled back).
    """
    session_id = uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_llm_node(node_id="node-A"),
    )

    async with _compose_operation(service, session_id) as context:
        with pytest.raises(ValueError, match=r"node-does-not-exist|not present"):
            await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="node-does-not-exist",
                tool_call_id="call_42",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="A draft of cool",
                model_identifier="anthropic/claude-opus-4-7",
                model_version="2026-05-01",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )

    with service._engine.begin() as conn:
        count = conn.execute(
            select(interpretation_events_table).where(interpretation_events_table.c.session_id == str(session_id))
        ).fetchall()
    assert count == [], "interpretation_events must be empty after writer-boundary raise"


async def _create_prompt_card_after_node_removed(service: SessionServiceImpl) -> UUID:
    """Surface a prompt card for a node a newer head no longer has."""
    session_id = uuid4()
    anchor = await _seed_state_with_llm_node(service, session_id=session_id, node=_prompt_template_review_node())
    await _save_composition_state(
        service,
        session_id,
        CompositionStateData(nodes=[], metadata_={"name": "Phase 5b Test", "description": ""}, is_valid=True),
        provenance="tool_call",
    )
    await service.create_pending_interpretation_event(
        session_id=session_id,
        composition_state_id=anchor.id,
        affected_node_id="identify_colour",
        tool_call_id="call_prompt_template",
        user_term="llm_prompt_template:identify_colour",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft="Read {{ row.html }} and return JSON.",
        model_identifier="anthropic/claude-opus-4-7",
        model_version="2026-05-01",
        provider="anthropic",
        composer_skill_hash="a" * 64,
    )
    return session_id


def _prompt_review_rows(service: SessionServiceImpl) -> tuple[list[Any], list[Any]]:
    with service._engine.begin() as conn:
        events = conn.execute(select(interpretation_events_table)).fetchall()
        snapshots = conn.execute(select(prompt_review_snapshots_table)).fetchall()
    return events, snapshots


@pytest.mark.asyncio
async def test_planner_refuses_prompt_card_whose_node_left_the_live_state(service) -> None:
    """The planner is the first refusal: its live identity lookup cannot find
    the node, and with no pending card to reconcile it re-raises."""
    with pytest.raises(InterpretationNodeMissingError):
        await _create_prompt_card_after_node_removed(service)
    assert _prompt_review_rows(service) == ([], [])


@pytest.mark.asyncio
async def test_writer_refuses_prompt_card_it_cannot_snapshot_even_if_planner_admits_it(service, monkeypatch) -> None:
    """Every stored prompt card has a snapshot, independently of the planner.

    A planner regression is simulated by planning against the anchor state as
    though it were live; the writer still finds no live node to snapshot and
    refuses before any write, so no event exists without its snapshot."""
    real_plan = _SessionPendingInterpretationPlanner.plan

    def _plan_against_anchor(command: Any, snapshot: Any, validator: Any, *, policy: Any) -> Any:
        entered()
        return real_plan(command, replace(snapshot, live_state=snapshot.anchor_state), validator, policy=policy)

    monkeypatch.setattr(_SessionPendingInterpretationPlanner, "plan", staticmethod(_plan_against_anchor))
    with require_stage_entry() as entered, pytest.raises(AuditIntegrityError, match="no live node to snapshot"):
        await _create_prompt_card_after_node_removed(service)
    assert _prompt_review_rows(service) == ([], [])


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_requires_explicit_kind(service) -> None:
    """The writer must not silently classify omitted kinds as vague_term."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    with pytest.raises(TypeError, match="kind"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_missing_kind",
            user_term="cool",
            llm_draft="A draft of cool",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_rejects_raw_kind_string(service) -> None:
    """Raw strings must not be coerced into the vague-term enum."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    with pytest.raises(ValueError, match=r"kind must be InterpretationKind"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_raw_kind",
            user_term="cool",
            kind="invented_source",  # type: ignore[arg-type]
            llm_draft="A draft of cool",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


@pytest.mark.asyncio
async def test_create_pending_prompt_template_review_rejects_non_string_template(service) -> None:
    """Writer-boundary corruption must name the prompt template type anomaly."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_llm_node(prompt_template=42),  # type: ignore[arg-type]
    )

    with pytest.raises(ValueError, match=r"options\.prompt_template is not a string"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_bad_template",
            user_term="llm_prompt_template:llm_transform_1",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft="42",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_accepts_invented_source_component(service) -> None:
    """Invented-source surfaces bind to the source component, not an LLM node."""
    session_id = uuid4()
    state = await _seed_state_with_source(service, session_id=session_id)

    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    assert event.choice is InterpretationChoice.PENDING
    assert event.interpretation_source is InterpretationSource.USER_APPROVED
    assert event.kind is InterpretationKind.INVENTED_SOURCE
    assert event.affected_node_id == SOURCE_COMPONENT_ID


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_rejects_invented_source_without_authoring(service) -> None:
    """The service is authoritative for the persisted source_authoring contract."""
    session_id = uuid4()
    state = await _seed_state_with_source(
        service,
        session_id=session_id,
        source=_llm_generated_source(with_authoring=False),
    )

    with pytest.raises(ValueError, match=SOURCE_AUTHORING_KEY):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_rejects_invented_source_without_pending_requirement(service) -> None:
    """The writer boundary requires the review site that resolution will consume."""
    session_id = uuid4()
    source = _llm_generated_source()
    options = dict(source["options"])
    del options[INTERPRETATION_REQUIREMENTS_KEY]
    source["options"] = options
    state = await _seed_state_with_source(
        service,
        session_id=session_id,
        source=source,
    )

    with pytest.raises(ValueError, match=r"pending 'invented_source' requirement"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


# --------------------------------------------------------------------------- #
# resolve_interpretation_event
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_03_resolve_accepted_as_drafted_uses_llm_draft(service) -> None:
    """Spec test 3: accepted_as_drafted ⇒ accepted_value = llm_draft."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier="anthropic/claude-sonnet-4-7",
        runtime_model_version="2026-05-02",
    )

    assert resolved.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
    assert resolved.accepted_value == "Innovative and creative"
    assert resolved.resolved_at is not None
    assert resolved.actor == "user:alice"
    assert resolved.runtime_model_identifier_at_resolve == "anthropic/claude-sonnet-4-7"
    assert resolved.runtime_model_version_at_resolve == "2026-05-02"
    assert resolved.kind is InterpretationKind.VAGUE_TERM
    assert resolved.hash_domain_version == "v2"
    assert resolved.arguments_hash is not None
    assert len(resolved.arguments_hash) == 64
    assert resolved.approved_prompt_artifact_hash is not None
    assert len(resolved.approved_prompt_artifact_hash) == 64

    # A new composition state row exists at version+1 with interpretation_resolve provenance.
    assert new_state.version == state.version + 1
    assert new_state.nodes is not None
    patched = next(n for n in new_state.nodes if n["id"] == "llm_transform_1")
    # Patched prompt and resolved hash live inside ``options`` so they survive
    # ``state_from_record`` and reach the runtime YAML.
    patched_template = patched["options"]["prompt_template"]
    assert "{{interpretation:cool}}" not in patched_template
    assert "Innovative and creative" in patched_template
    assert patched["options"]["approved_prompt_artifact_hash"] == resolved.approved_prompt_artifact_hash

    # Verify provenance in DB.
    with service._engine.begin() as conn:
        state_row = conn.execute(select(composition_states_table).where(composition_states_table.c.id == str(new_state.id))).one()
    assert state_row.provenance == "interpretation_resolve"


@pytest.mark.asyncio
async def test_resolve_preserves_authored_display_title_and_event_link(service) -> None:
    session_id = uuid4()
    node = _structured_llm_node(draft="Innovative and creative")
    node["options"][INTERPRETATION_REQUIREMENTS_KEY][0]["display_title"] = "Definition of cool"
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=node)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_title",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )
    assert new_state.nodes is not None
    requirement = new_state.nodes[0]["options"][INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["display_title"] == "Definition of cool"
    assert requirement["event_id"] == str(resolved.id)
    assert requirement["user_term"] == resolved.user_term == "cool"
    assert requirement["accepted_value"] == resolved.accepted_value == "Innovative and creative"
    assert requirement["resolved_prompt_template_hash"] == stable_hash("Innovative and creative")


@pytest.mark.asyncio
async def test_resolve_interpretation_event_preserves_named_sources(service) -> None:
    """Interpretation approval must not collapse multi-source composer state."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources={
                "orders": {
                    "plugin": "csv",
                    "on_success": "orders_rows",
                    "options": {"path": "orders.csv", "schema": {"mode": "observed"}},
                    "on_validation_failure": "discard",
                },
                "customers": {
                    "plugin": "csv",
                    "on_success": "customers_rows",
                    "options": {"path": "customers.csv", "schema": {"mode": "observed"}},
                    "on_validation_failure": "discard",
                },
            },
            nodes=[_llm_node()],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    _resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier="anthropic/claude-sonnet-4-7",
        runtime_model_version="2026-05-02",
    )

    assert new_state.sources is not None
    assert set(new_state.sources) == {"orders", "customers"}
    assert new_state.sources["orders"]["on_success"] == "orders_rows"


@pytest.mark.asyncio
async def test_03b_resolve_recomputes_validation_for_patched_live_state(service) -> None:
    """Resolve must not carry stale unresolved-placeholder validation errors.

    A compose turn can persist a pending interpretation event and later leave
    the current state row marked invalid because runtime Jinja validation saw
    the unresolved ``{{interpretation:<term>}}`` placeholder. Resolving the
    event patches that placeholder out of the live state; the new
    interpretation_resolve row must recompute authoring validity instead of
    copying the stale error from the pre-resolve live row.
    """
    session_id = uuid4()
    surfacing_state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfacing_state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    stale_error = "Invalid Jinja2 template: expected token 'end of print statement', got ':'"
    await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[_llm_node()],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=False,
            validation_errors=[CompositionValidationError(message=stale_error, error_code=None, component=None)],
        ),
        provenance="session_seed",
    )

    _resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert stale_error not in [error.message for error in new_state.validation_errors or ()]


_GRAPH_STRUCTURE_ERROR = (
    "Schema contract violation: edge 'row_union_1' → 'map1'\n"
    "  Consumer (field_mapper) requires fields: ['summary']\n"
    "  Producer (row_union:stack) guarantees: (none - dynamic schema)"
)


def _runtime_preflight_result(*, is_valid: bool, messages: tuple[str, ...] = ()):
    from elspeth.web.execution.schemas import (
        ValidationError as RuntimeValidationError,
    )
    from elspeth.web.execution.schemas import (
        ValidationReadiness,
        ValidationResult,
    )

    return ValidationResult(
        is_valid=is_valid,
        checks=[],
        errors=[
            RuntimeValidationError(
                component_id="map1",
                component_type="transform",
                message=message,
                suggestion=None,
                error_code=None,
            )
            for message in messages
        ],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=is_valid,
            completion_ready=is_valid,
            blockers=[],
        ),
    )


def _preflight_service(engine, runtime_preflight) -> SessionServiceImpl:
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        runtime_preflight=runtime_preflight,
    )


def _authoring_valid_pipeline_dict() -> dict:
    """Full source→llm→output pipeline that passes ``state.validate()``.

    The runtime-preflight merge only runs after the authoring gate passes, so
    these tests need a state whose only possible invalidity is runtime-level.
    """
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="input",
            options={"path": "/tmp/input.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="llm_transform_1",
                node_type="transform",
                plugin="llm",
                input="input",
                on_success="out",
                on_error="discard",
                options={
                    "system_prompt": "You rate items against the user's criterion. Reply with a score from 1 to 5.",
                    "prompt_template": "Rate how {{interpretation:cool}} this is.",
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
        outputs=(
            OutputSpec(
                name="out",
                plugin="json",
                options={"path": "/tmp/out.json", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()


async def _seed_authoring_valid_state(
    service: SessionServiceImpl,
    *,
    session_id: UUID,
    is_valid: bool = True,
    validation_errors: list[CompositionValidationError] | None = None,
    insert_session: bool = True,
) -> CompositionStateRecord:
    if insert_session:
        with service._engine.begin() as conn:
            _insert_session(conn, str(session_id))
    pipeline = _authoring_valid_pipeline_dict()
    return await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources=pipeline["sources"],
            nodes=pipeline["nodes"],
            edges=pipeline["edges"],
            outputs=pipeline["outputs"],
            metadata_=pipeline["metadata"],
            is_valid=is_valid,
            validation_errors=validation_errors,
        ),
        provenance="tool_call",
    )


async def _seed_inline_reference_review_state(
    service: SessionServiceImpl, *, session_id: UUID, blob_id: UUID, content: bytes
) -> tuple[CompositionStateRecord, BlobRecord]:
    await _seed_authoring_valid_state(service, session_id=session_id)
    digest = hashlib.sha256(content).hexdigest()
    pipeline = _authoring_valid_pipeline_dict()
    pipeline["nodes"].insert(
        0,
        {
            "id": "lookup",
            "node_type": "transform",
            "plugin": "reference_join",
            "input": "input",
            "on_success": "lookup_out",
            "on_error": "discard",
            "options": {
                "reference_content": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": digest},
                "reference_format": "csv",
                "reference_key_name": "sku",
                "key_field": "sku",
                "output": {"description": "ref['description']"},
            },
        },
    )
    pipeline["nodes"][1]["input"] = "lookup_out"
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources=pipeline["sources"],
            nodes=pipeline["nodes"],
            edges=pipeline["edges"],
            outputs=pipeline["outputs"],
            metadata_=pipeline["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    record = BlobRecord(
        id=blob_id,
        session_id=session_id,
        filename="reference.csv",
        mime_type="text/csv",
        size_bytes=len(content),
        content_hash=digest,
        storage_path="/tmp/session-preflight-reference.csv",
        created_at=datetime.now(UTC),
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )
    with service._engine.begin() as conn:
        conn.execute(
            insert(blobs_table).values(
                id=str(blob_id),
                session_id=str(session_id),
                filename=record.filename,
                mime_type=record.mime_type,
                size_bytes=record.size_bytes,
                content_hash=record.content_hash,
                storage_path=record.storage_path,
                created_at=record.created_at,
                created_by=record.created_by,
                source_description=None,
                status=record.status,
                creation_modality=record.creation_modality.value,
            )
        )
    return state, record


@pytest.mark.asyncio
async def test_pending_inline_reference_uses_prepared_bytes_in_runtime_preflight(engine) -> None:
    content = b"sku,description\nhats,A fine hat\n"
    session_id = uuid4()
    blob_id = uuid4()
    record_holder: list[BlobRecord] = []
    preflight_bytes: list[bytes] = []

    def read_blob(context: SessionOperationContext, requested_id: UUID) -> tuple[BlobRecord, bytes]:
        assert context.fence.session_id == str(session_id)
        assert requested_id == blob_id
        return record_holder[0], content

    def runtime_preflight(_state, _user_id, _session_id, _plugin_snapshot, blob_get_content):
        preflight_bytes.append(blob_get_content(blob_id)[1])
        return _runtime_preflight_result(is_valid=True)

    service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        runtime_preflight=runtime_preflight,
        inline_blob_read=read_blob,
    )
    state, record = await _seed_inline_reference_review_state(service, session_id=session_id, blob_id=blob_id, content=content)
    record_holder.append(record)
    with engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == str(session_id)).values(interpretation_review_disabled=True))

    async with _compose_operation(service, session_id) as context:
        event = (
            await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="llm_transform_1",
                tool_call_id="call_inline_pending",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="creative",
                model_identifier="test-model",
                model_version="test-version",
                provider="test",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event
    assert event.choice is InterpretationChoice.OPTED_OUT
    assert preflight_bytes == [content]


@pytest.mark.asyncio
async def test_resolve_inline_reference_uses_prepared_bytes(engine) -> None:
    content = b"sku,description\nhats,A fine hat\n"
    session_id = uuid4()
    blob_id = uuid4()
    record_holder: list[BlobRecord] = []
    preflight_bytes: list[bytes] = []

    def read_blob(_context: SessionOperationContext, requested_id: UUID) -> tuple[BlobRecord, bytes]:
        assert requested_id == blob_id
        return record_holder[0], content

    def runtime_preflight(_state, _user_id, _session_id, _plugin_snapshot, blob_get_content):
        preflight_bytes.append(blob_get_content(blob_id)[1])
        return _runtime_preflight_result(is_valid=True)

    service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        runtime_preflight=runtime_preflight,
        inline_blob_read=read_blob,
    )
    state, record = await _seed_inline_reference_review_state(service, session_id=session_id, blob_id=blob_id, content=content)
    record_holder.append(record)
    async with _compose_operation(service, session_id) as context:
        event = (
            await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="llm_transform_1",
                tool_call_id="call_inline_resolve",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="creative",
                model_identifier="test-model",
                model_version="test-version",
                provider="test",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event
        _resolved, new_state = await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            session_operation_context=context,
        )
    assert new_state.is_valid is True
    assert preflight_bytes == [content]


@pytest.mark.asyncio
@pytest.mark.parametrize("blob_update", [{"status": "error"}, {"mime_type": "application/json"}])
async def test_pending_inline_reference_refuses_blob_row_changed_after_read(engine, blob_update: dict[str, str]) -> None:
    content = b"sku,description\nhats,A fine hat\n"
    session_id = uuid4()
    blob_id = uuid4()
    record_holder: list[BlobRecord] = []

    def read_blob(_context: SessionOperationContext, _requested_id: UUID) -> tuple[BlobRecord, bytes]:
        with engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == str(blob_id)).values(**blob_update))
        return record_holder[0], content

    service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        runtime_preflight=lambda *_args: _runtime_preflight_result(is_valid=True),
        inline_blob_read=read_blob,
    )
    state, record = await _seed_inline_reference_review_state(service, session_id=session_id, blob_id=blob_id, content=content)
    record_holder.append(record)
    with engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == str(session_id)).values(interpretation_review_disabled=True))

    async with _compose_operation(service, session_id) as context:
        with pytest.raises(AuditIntegrityError, match="inline blob changed"):
            await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="llm_transform_1",
                tool_call_id="call_inline_stale",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="creative",
                model_identifier="test-model",
                model_version="test-version",
                provider="test",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
    with engine.connect() as conn:
        assert conn.execute(select(interpretation_events_table.c.id).where(interpretation_events_table.c.id.is_not(None))).all() == []


def test_inline_snapshot_refuses_modality_swap_with_identical_bytes() -> None:
    """Replacement may change trust provenance while retaining the same hash and size."""
    session_id = uuid4()
    blob_id = uuid4()
    content = b"prompt text"
    digest = hashlib.sha256(content).hexdigest()
    record = BlobRecord(
        id=blob_id,
        session_id=session_id,
        filename="prompt.txt",
        mime_type="text/plain",
        size_bytes=len(content),
        content_hash=digest,
        storage_path="/tmp/inline-prompt.txt",
        created_at=datetime.now(UTC),
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )
    source_records = {blob_id: (record, content)}
    snapshot = SessionInlineBlobSnapshot(refs=frozenset(), records=source_records)
    source_records.clear()
    assert snapshot.content(blob_id) == (record, content)
    row = SimpleNamespace(
        session_id=str(session_id),
        status="ready",
        content_hash=digest,
        size_bytes=len(content),
        filename=record.filename,
        mime_type=record.mime_type,
        storage_path=record.storage_path,
        created_by=record.created_by,
        source_description=record.source_description,
        creation_modality=CreationModality.LLM_GENERATED.value,
        created_from_message_id="composer-message",
        creating_model_identifier="model",
        creating_model_version="v1",
        creating_provider="provider",
        creating_composer_skill_hash="a" * 64,
        creating_arguments_hash="b" * 64,
    )
    conn = MagicMock(spec=Connection)
    conn.execute.return_value.one_or_none.return_value = row

    with pytest.raises(AuditIntegrityError, match="inline blob changed"):
        snapshot.assert_current_rows(conn, session_id=session_id)


@pytest.mark.asyncio
async def test_resolve_persists_runtime_preflight_verdict_over_authoring_validity(engine) -> None:
    """battery-r5 g08-s2/s3 (elspeth-155947ca47): resolve must not flip a
    runtime-invalid state to is_valid=true.

    The persisted ``is_valid`` contract is the full runtime-preflight verdict
    (the compose path persists ``validate_pipeline``'s outcome). The resolution
    writer re-validates the patched state; when a runtime preflight is wired it
    must persist that verdict — a graph_structure violation only the engine
    graph build can see keeps the row invalid and disclosed, even though the
    authoring-only validator passes the patched state.
    """
    preflight_calls: list[tuple] = []

    def runtime_preflight(state, user_id, session_id, plugin_snapshot):
        preflight_calls.append((state, user_id, session_id, plugin_snapshot))
        return _runtime_preflight_result(is_valid=False, messages=(_GRAPH_STRUCTURE_ERROR,))

    service = _preflight_service(engine, runtime_preflight)
    session_id = uuid4()
    surfacing_state = await _seed_authoring_valid_state(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfacing_state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_preflight_verdict",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    # The live row was persisted invalid by the compose path (runtime verdict).
    await _seed_authoring_valid_state(
        service,
        session_id=session_id,
        is_valid=False,
        validation_errors=[CompositionValidationError(message=_GRAPH_STRUCTURE_ERROR, error_code=None, component=None)],
        insert_session=False,
    )

    _resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert new_state.is_valid is False
    assert _GRAPH_STRUCTURE_ERROR in [error.message for error in new_state.validation_errors or ()]
    (call,) = preflight_calls
    called_state, called_user_id, called_session_id, called_snapshot = call
    assert called_user_id == "alice"
    assert called_session_id == str(session_id)
    assert called_snapshot is None  # no plugin_snapshot_factory in this fixture
    # The preflight must see the PATCHED state — the placeholder is consumed.
    patched_node = next(node for node in called_state.nodes if node.id == "llm_transform_1")
    assert "{{interpretation:cool}}" not in patched_node.options["prompt_template"]
    assert "Innovative and creative" in patched_node.options["prompt_template"]


@pytest.mark.asyncio
async def test_resolve_runtime_preflight_valid_persists_true(engine) -> None:
    """A passing runtime preflight keeps the resolve row valid (no blanket False)."""

    def runtime_preflight(_state, _user_id, _session_id, _plugin_snapshot):
        return _runtime_preflight_result(is_valid=True)

    service = _preflight_service(engine, runtime_preflight)
    session_id = uuid4()
    surfacing_state = await _seed_authoring_valid_state(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfacing_state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_preflight_valid",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    _resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert new_state.is_valid is True
    assert new_state.validation_errors is None


@pytest.mark.asyncio
async def test_opt_out_auto_resolve_persists_runtime_preflight_verdict(engine) -> None:
    """The opt-out auto-resolve state writer shares the resolve path's contract:
    a runtime-invalid patched state persists is_valid=False with the finding
    disclosed (second writer at _prepare_or_create_pending_interpretation_event).
    """

    def runtime_preflight(_state, _user_id, _session_id, _plugin_snapshot):
        return _runtime_preflight_result(is_valid=False, messages=(_GRAPH_STRUCTURE_ERROR,))

    service = _preflight_service(engine, runtime_preflight)
    session_id = uuid4()
    surfacing_state = await _seed_authoring_valid_state(service, session_id=session_id)
    with service._engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == str(session_id)).values(interpretation_review_disabled=True))

    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfacing_state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_preflight_opt_out",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    assert event.choice is InterpretationChoice.OPTED_OUT

    current_state = await service.get_current_state(session_id)
    assert current_state is not None
    assert current_state.is_valid is False
    assert _GRAPH_STRUCTURE_ERROR in [error.message for error in current_state.validation_errors or ()]


@pytest.mark.asyncio
async def test_resolve_interpretation_preserves_validator_text(service, monkeypatch) -> None:
    session_id = uuid4()
    surfacing_state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=surfacing_state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_closed_validation",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="test-model",
            model_version="v1",
            provider="test-provider",
            composer_skill_hash="a" * 64,
        )
    ).event
    await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[_llm_node()],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=False,
            validation_errors=[CompositionValidationError(message="stale unresolved placeholder", error_code=None, component=None)],
            composer_meta=None,
        ),
        provenance="session_seed",
    )
    canary = "/srv/private.csv token=VALIDATION-CREDENTIAL-CANARY"
    monkeypatch.setattr(
        service,
        "_validate_patched_composition_state",
        lambda _state, *, validation_inputs, session_id, user_id: ValidationSummary(
            is_valid=False,
            errors=(ValidationEntry(component="node", message=canary, severity="high"),),
        ),
    )

    _resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert new_state.validation_errors == (CompositionValidationError(message=canary, error_code=None, component="node"),)


@pytest.mark.asyncio
async def test_04_resolve_amended_uses_amended_value(service) -> None:
    """Spec test 4: amended ⇒ accepted_value = amended_value."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.AMENDED,
        amended_value="Strikingly original",
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    assert resolved.choice is InterpretationChoice.AMENDED
    assert resolved.accepted_value == "Strikingly original"
    assert new_state.version == state.version + 1
    patched = next(n for n in new_state.nodes if n["id"] == "llm_transform_1")
    patched_template = patched["options"]["prompt_template"]
    assert "Strikingly original" in patched_template
    assert "{{interpretation:cool}}" not in patched_template


async def _review_row(service, sid: UUID, *, shared: bool = False) -> ReadinessRow:
    panel = ReadinessService(
        execution_service=_ExecutionServiceDouble(_OK), session_service=service, scoped_secret_resolver=_ScopedSecretResolverDouble(())
    )
    kind = SessionOperationKind.COMPOSE if shared else SessionOperationKind.BLOB_READ
    async with _compose_operation(service, sid, kind) as context:
        snapshot = await panel.compute_snapshot(session_id=sid, user_id="alice", session_operation_context=context, fresh=shared)
    if shared:
        snapshot = _public_audit_readiness(snapshot)
    return next(row for row in snapshot.rows if row.id == "llm_interpretations")


@pytest.mark.asyncio
async def test_readiness_tracks_only_approvals_carried_by_the_current_composition(service) -> None:
    sid, original, event = await _create_prompt_template_interpretation_event(service)
    resolved, head = await service.resolve_interpretation_event(
        session_id=sid,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=await reviewed_anchor_for(service, sid, event.id),
    )
    assert resolved.composition_state_id == original.id != head.id
    row = await _review_row(service, sid)
    assert row.status == "ok" and row.summary == "1 interpretation resolved"
    assert row.detail == "identify_colour — No runtime model pinned at review"
    assert head.nodes
    edited = await service.save_composition_state(
        sid, CompositionStateData(nodes=[*head.nodes, _llm_node()], metadata_=head.metadata_, is_valid=True), provenance="tool_call"
    )
    assert await _review_row(service, sid, shared=True) == row
    await _create_term_card(service, edited)
    mixed = await _review_row(service, sid)
    assert mixed.status == "warning" and mixed.summary == "1 pending interpretation review"
    assert mixed.component_ids == ("identify_colour", "llm_transform_1")
    assert mixed.detail == "- cool (node llm_transform_1)"
    await service.save_composition_state(
        sid, CompositionStateData(nodes=[_llm_node(node_id="other")], metadata_=head.metadata_, is_valid=True), provenance="tool_call"
    )
    assert (await _review_row(service, sid)).status == "not_applicable"
    other, state, pending = await _create_prompt_template_interpretation_event(service)
    assert await service.list_interpretation_events(other, composition_state_id=state.id, or_resolved_event_ids=(str(event.id),)) == [
        pending
    ]


@pytest.mark.asyncio
async def test_resolve_prompt_template_review_records_hash_without_rewriting_template(service) -> None:
    """Prompt-template review stamps the explicit requirement and hash only."""
    session_id, _state, event = await _create_prompt_template_interpretation_event(service)

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=await reviewed_anchor_for(service, session_id, event.id),
    )

    assert resolved.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    assert resolved.hash_domain_version == "v2"
    assert resolved.accepted_value == event.llm_draft
    assert resolved.approved_prompt_artifact_hash == approved_prompt_artifact_hash(prompt_template=event.llm_draft, system_prompt=None)
    node = next(node for node in new_state.nodes if node["id"] == "identify_colour")
    assert node["options"]["prompt_template"] == event.llm_draft
    assert node["options"]["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash(
        prompt_template=event.llm_draft, system_prompt=None
    )
    requirement = node["options"][INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value
    assert requirement["status"] == "resolved"
    assert requirement["event_id"] == str(event.id)
    assert requirement["accepted_value"] == event.llm_draft
    assert requirement["resolved_prompt_template_hash"] == stable_hash(event.llm_draft)


@pytest.mark.asyncio
async def test_resolve_profiled_llm_review_revalidates_lowered_contract(engine) -> None:
    """Interpretation writes must validate the executable profile binding.

    The persisted node intentionally carries only the audit-safe ``profile``
    alias.  Validating that authored shape directly cannot construct the LLM
    pass-through transform and therefore collapses its output guarantees to
    empty.  The interpretation writer must use the same transient profile
    lowering as ordinary composition before persisting its new validity state.
    """
    from pathlib import Path

    from pydantic import SecretBytes

    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.web.config import WebSettings
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    settings = WebSettings(
        data_dir=Path("/tmp/profiled-interpretation-test"),
        secret_key="profiled-interpretation-test-key",
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(bytes(range(32))),
        llm_profiles={
            "tutorial": {
                "provider": "bedrock",
                "model": "bedrock/zai.glm-5",
                "region_name": "ap-northeast-1",
            }
        },
        default_llm_profile="tutorial",
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    llm_id = PluginId("transform", "llm")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=policy.policy_hash,
        principal_scope="local:alice",
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=((llm_id, ("tutorial",)),),
        selected_profile_aliases=((llm_id, "tutorial"),),
        binding_generation_fingerprint="profiled-interpretation-test-generation",
    )
    policy_service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        plugin_snapshot_factory=lambda _user_id: snapshot,
        operator_profile_registry=profiles,
        catalog=create_catalog_service(),
    )

    system_prompt = "You summarise web pages. Reply with a short summary only."
    prompt_template = "Summarize {{ row.page_text }}."
    # A node carrying both roles is reviewed as one two-section prompt surface.
    review_draft = f"System prompt:\n{system_prompt}\n\nPrompt template:\n{prompt_template}"
    user_term = "llm_prompt_template:llm1"
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="llm_in",
            options={
                "path": "/tmp/input.csv",
                "schema": {"mode": "observed", "guaranteed_fields": ["page_text", "url"]},
            },
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="llm1",
                node_type="transform",
                plugin="llm",
                input="llm_in",
                on_success="map_in",
                on_error="discard",
                options={
                    "profile": "tutorial",
                    "system_prompt": system_prompt,
                    "prompt_template": prompt_template,
                    "required_input_fields": ["page_text"],
                    "response_field": "summary",
                    "schema": {"mode": "observed", "guaranteed_fields": ["summary"]},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "prompt_template_review",
                            "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                            "user_term": user_term,
                            "status": "pending",
                            "draft": review_draft,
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
            NodeSpec(
                id="map1",
                node_type="transform",
                plugin="field_mapper",
                input="map_in",
                on_success="output",
                on_error="discard",
                options={
                    "mapping": {"url": "url", "summary": "summary"},
                    "select_only": True,
                    "required_input_fields": ["url", "summary"],
                    "schema": {"mode": "observed"},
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
        outputs=(
            OutputSpec(
                name="output",
                plugin="json",
                options={"path": "/tmp/output.json", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="Profiled interpretation", description=""),
        version=1,
    )
    state_dict = state.to_dict()

    async def save_profiled_state(*, review_disabled: bool = False) -> tuple[UUID, CompositionStateRecord]:
        session_id = uuid4()
        with policy_service._engine.begin() as conn:
            _insert_session(conn, str(session_id))
            if review_disabled:
                conn.execute(
                    update(sessions_table).where(sessions_table.c.id == str(session_id)).values(interpretation_review_disabled=True)
                )
        saved_state = await _save_composition_state(
            policy_service,
            session_id,
            CompositionStateData(
                sources=state_dict["sources"],
                nodes=state_dict["nodes"],
                edges=state_dict["edges"],
                outputs=state_dict["outputs"],
                metadata_=state_dict["metadata"],
                is_valid=True,
            ),
            provenance="tool_call",
        )
        return session_id, saved_state

    session_id, saved = await save_profiled_state()
    async with _compose_operation(policy_service, session_id) as context:
        event = (
            await policy_service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=saved.id,
                affected_node_id="llm1",
                tool_call_id="call_profiled_prompt_template",
                user_term=user_term,
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                llm_draft=review_draft,
                model_identifier="composer-model",
                model_version="composer-model",
                provider="openrouter",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event

    _resolved, new_state = await policy_service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=await reviewed_anchor_for(policy_service, session_id, event.id),
    )

    assert new_state.is_valid is True
    assert new_state.validation_errors is None

    opted_out_session_id, opted_out_saved = await save_profiled_state(review_disabled=True)
    async with _compose_operation(policy_service, opted_out_session_id) as context:
        opted_out_event = (
            await policy_service.create_pending_interpretation_event(
                session_id=opted_out_session_id,
                composition_state_id=opted_out_saved.id,
                affected_node_id="llm1",
                tool_call_id="call_profiled_prompt_template_opt_out",
                user_term=user_term,
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                llm_draft=review_draft,
                model_identifier="composer-model",
                model_version="composer-model",
                provider="openrouter",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event
    opted_out_state = await policy_service.get_current_state(opted_out_session_id)

    assert opted_out_event.choice is InterpretationChoice.OPTED_OUT
    assert opted_out_state is not None
    assert opted_out_state.is_valid is True
    assert opted_out_state.validation_errors is None


@pytest.mark.asyncio
async def test_resolve_prompt_template_review_rejects_amended(service) -> None:
    """Prompt-template amendments are deferred until a dedicated safe editor exists."""
    session_id, _state, event = await _create_prompt_template_interpretation_event(service)

    with pytest.raises(ValueError, match=r"llm_prompt_template.*amendment|amended"):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="Read {{ row.html }} and return CSV.",
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_resolve_invented_source_updates_authoring_metadata_without_mutating_payload(service) -> None:
    """Invented-source resolution stamps review metadata while preserving source payload."""
    session_id = uuid4()
    content_hash = stable_hash({"urls": ["https://example.gov.au"]})
    state = await _seed_state_with_source(
        service,
        session_id=session_id,
        source=_llm_generated_source(content_hash=content_hash),
        nodes=None,
    )
    assert state.sources is not None
    original_source = state.sources[SOURCE_COMPONENT_ID]
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert resolved.kind is InterpretationKind.INVENTED_SOURCE
    assert resolved.accepted_value == event.llm_draft
    assert new_state.nodes is state.nodes is None
    assert new_state.sources is not None
    new_source = new_state.sources[SOURCE_COMPONENT_ID]
    assert new_source is not None
    assert original_source is not None
    assert new_source["plugin"] == original_source["plugin"]
    assert new_source["on_success"] == original_source["on_success"]
    assert new_source["on_validation_failure"] == original_source["on_validation_failure"]
    assert new_source["options"]["path"] == original_source["options"]["path"]
    authoring = new_source["options"][SOURCE_AUTHORING_KEY]
    assert authoring["content_hash"] == content_hash
    assert authoring["review_event_id"] == str(event.id)
    assert authoring["resolved_kind"] == InterpretationKind.INVENTED_SOURCE.value
    requirement = new_source["options"][INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["status"] == "resolved"
    assert requirement["event_id"] == str(event.id)
    assert requirement["accepted_value"] == event.llm_draft
    assert requirement["accepted_artifact_hash"] == content_hash


@pytest.mark.asyncio
async def test_invented_source_splice_preserves_siblings_and_refuses_damage_before_resolution(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    affected_node_id = "source:primary"
    user_term = "inline_source_url_list"
    draft = "https://example.gov.au"
    content_hash = stable_hash({"urls": [draft]})
    written = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources={
                "z_sibling": _llm_generated_source(content_hash=stable_hash({"other": "source"})),
                "primary": _llm_generated_source(content_hash=content_hash),
                "other": _llm_generated_source(),
            },
            nodes=[],
            metadata_={"name": "Stored siblings", "description": ""},
        ),
        provenance="tool_call",
    )
    (restored,) = await service.get_state_versions(session_id)
    assert restored == written
    assert restored.sources is not None
    assert list(restored.sources) == ["z_sibling", "primary", "other"]

    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=restored.id,
            affected_node_id=affected_node_id,
            tool_call_id="call_source_review",
            user_term=user_term,
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft=draft,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    assert event.choice is InterpretationChoice.PENDING
    patched_sources, nodes, prompt_hash = _resolve_invented_source(
        restored,
        event_id=str(event.id),
        affected_node_id=affected_node_id,
        user_term=user_term,
        llm_draft=draft,
        accepted_value=draft,
    )

    assert list(patched_sources) == list(restored.sources)
    assert patched_sources["other"] is restored.sources["other"]
    assert patched_sources["z_sibling"] is restored.sources["z_sibling"]
    assert patched_sources["primary"] is not restored.sources["primary"]
    assert deep_thaw(restored.sources["primary"]) == _llm_generated_source(content_hash=content_hash)
    patched_options = deep_thaw(patched_sources["primary"])["options"]
    assert patched_options[SOURCE_AUTHORING_KEY]["review_event_id"] == str(event.id)
    assert patched_options[INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_artifact_hash"] == content_hash
    assert nodes is restored.nodes
    assert prompt_hash is None

    broken = {**restored.sources, "other": 17}
    with pytest.raises(CompositionRestoreError, match="source must be an object with text keys"):
        state_from_record(replace(restored, sources=broken))
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_states_table)
            .where(composition_states_table.c.id == str(restored.id))
            .values(sources=envelope_state_column(broken))
        )
    expected_versions = await service.get_state_versions(session_id)
    assert expected_versions[0].id == restored.id
    async with _compose_operation(service, session_id) as context:
        with pytest.raises(AuditIntegrityError) as refused:
            await service.resolve_interpretation_event(
                session_id=session_id,
                event_id=event.id,
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                amended_value=None,
                actor="user:alice",
                session_operation_context=context,
            )
    assert isinstance(refused.value.__cause__, CompositionRestoreError)
    assert "source must be an object with text keys" in str(refused.value.__cause__)
    assert await service.get_state_versions(session_id) == expected_versions
    assert await service.list_interpretation_events(session_id) == [event]


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_resolve", [False, True], ids=["accepted", "opt-out"])
async def test_invented_source_resolution_does_not_republish_malformed_nodes(service: SessionServiceImpl, auto_resolve: bool) -> None:
    session_id = uuid4()
    draft = "https://example.gov.au"
    state = await _seed_state_with_source(
        service,
        session_id=session_id,
        source=_llm_generated_source(content_hash=stable_hash({"urls": [draft]})),
    )
    with service._engine.begin() as conn:
        conn.execute(
            update(composition_states_table).where(composition_states_table.c.id == str(state.id)).values(nodes=envelope_state_column({}))
        )
        if auto_resolve:
            conn.execute(update(sessions_table).where(sessions_table.c.id == str(session_id)).values(interpretation_review_disabled=True))
    expected_versions = await service.get_state_versions(session_id)
    async with _compose_operation(service, session_id) as context:
        kwargs = {
            "session_id": session_id,
            "composition_state_id": state.id,
            "affected_node_id": SOURCE_COMPONENT_ID,
            "tool_call_id": "call_broken_sibling",
            "user_term": "inline_source_url_list",
            "kind": InterpretationKind.INVENTED_SOURCE,
            "llm_draft": draft,
            "model_identifier": "anthropic/claude-opus-4-7",
            "model_version": "2026-05-01",
            "provider": "anthropic",
            "composer_skill_hash": "a" * 64,
            "session_operation_context": context,
        }
        with pytest.raises(AuditIntegrityError) as refused:
            await service.create_pending_interpretation_event(**kwargs)
        assert isinstance(refused.value.__cause__, CompositionRestoreError)
        assert "Composition state nodes must be a list" in str(refused.value.__cause__)
    assert await service.get_state_versions(session_id) == expected_versions
    assert await service.list_interpretation_events(session_id) == []


@pytest.mark.asyncio
async def test_named_invented_source_reviews_resolve_independently_and_survive_reload(service) -> None:
    """Each named source binds its event and accepted hash to its own map entry."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    orders_hash = stable_hash({"orders": [1]})
    refunds_hash = stable_hash({"refunds": [2]})
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            sources={
                "orders": _llm_generated_source(content_hash=orders_hash),
                "refunds": _llm_generated_source(content_hash=refunds_hash),
            },
            nodes=[],
            metadata_={"name": "Named source review", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    orders_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="source:orders",
            tool_call_id="call_orders_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    refunds_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="source:refunds",
            tool_call_id="call_refunds_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    with pytest.raises(ValueError, match=r"invented_source.*amendment|amended"):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=orders_event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="changed orders",
            actor="user:alice",
        )

    _, orders_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=orders_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )
    assert orders_state.sources is not None
    assert orders_state.sources["orders"]["options"][SOURCE_AUTHORING_KEY]["review_event_id"] == str(orders_event.id)
    assert orders_state.sources["orders"]["options"][INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_artifact_hash"] == orders_hash
    assert orders_state.sources["refunds"]["options"][INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "pending"

    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=refunds_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )
    reloaded_record = await service.get_current_state(session_id)
    assert reloaded_record is not None
    reloaded = state_from_record(reloaded_record)
    assert materialize_state_for_execution(reloaded) == reloaded
    assert reloaded.sources["orders"].options[INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_artifact_hash"] == orders_hash
    assert reloaded.sources["refunds"].options[INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_artifact_hash"] == refunds_hash


@pytest.mark.asyncio
async def test_resolve_invented_source_rejects_amended(service) -> None:
    """Invented-source amendments are deferred until source payload editing exists."""
    session_id = uuid4()
    state = await _seed_state_with_source(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id=SOURCE_COMPONENT_ID,
            tool_call_id="call_source_review",
            user_term="inline_source_url_list",
            kind=InterpretationKind.INVENTED_SOURCE,
            llm_draft="https://example.gov.au",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    with pytest.raises(ValueError, match=r"invented_source.*amendment|amended"):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="https://example.gov.au\nhttps://dta.gov.au",
            actor="user:alice",
        )


@pytest.mark.asyncio
async def test_05_resolve_raises_on_double_resolve(service) -> None:
    """Spec test 5: TOCTOU guard via WHERE choice='pending'."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="A draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    with pytest.raises(ValueError):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="A second resolution",
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
        )


@pytest.mark.asyncio
async def test_06_resolve_raises_when_node_removed_since_surfacing(service) -> None:
    """Spec test 6: affected node removed from composition state since surfacing."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="A draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    # Advance composition state — the affected node disappears.
    await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[{"id": "different-node", "kind": "csv", "options": {}}],
            is_valid=True,
        ),
        provenance="tool_call",
    )

    with pytest.raises(ValueError):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
        )


async def _create_term_card(service: SessionServiceImpl, state: CompositionStateRecord) -> InterpretationEventRecord:
    created = await service.create_pending_interpretation_event(
        session_id=state.session_id,
        composition_state_id=state.id,
        affected_node_id="llm_transform_1",
        tool_call_id="call_42",
        user_term="cool",
        kind=InterpretationKind.VAGUE_TERM,
        llm_draft="A draft",
        model_identifier="anthropic/claude-opus-4-7",
        model_version="2026-05-01",
        provider="anthropic",
        composer_skill_hash="a" * 64,
    )
    return created.event


async def _save_prompt_without_the_term(service: SessionServiceImpl, session_id: UUID) -> None:
    node = _llm_node(prompt_template="No placeholder here at all.")
    data = CompositionStateData(nodes=[node], metadata_={"name": "Phase 5b Test", "description": ""}, is_valid=True)
    await _save_composition_state(service, session_id, data, provenance="tool_call")


def _term_card_row_and_versions(service: SessionServiceImpl, event: InterpretationEventRecord) -> tuple[Any, int]:
    with service._engine.begin() as conn:
        row = conn.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == str(event.id))).one()
        states = conn.execute(
            select(composition_states_table).where(composition_states_table.c.session_id == str(event.session_id))
        ).fetchall()
    return row, len(states)


@pytest.mark.asyncio
async def test_07_resolve_raises_when_placeholder_absent(service, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec test 7: the live prompt_template no longer holds the {{interpretation:<term>}} placeholder.

    The write that takes the term out closes its card, so the card is left
    open here by a write that does not look for the term.
    """
    event = await _create_term_card(service, await _seed_state_with_llm_node(service, session_id=uuid4()))
    with monkeypatch.context() as earlier_rule:
        earlier_rule.setattr(pending_interpretation, "_vague_term_placeholders", lambda *_args, **_kwargs: [object()])
        await _save_prompt_without_the_term(service, event.session_id)

    with pytest.raises(
        InterpretationPlaceholderConsumedError, match=r"^resolve_interpretation_event: .* no longer holds the reviewed term"
    ):
        await service.resolve_interpretation_event(
            session_id=event.session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
        )

    row, versions = _term_card_row_and_versions(service, event)
    assert row.choice == "pending"
    assert row.accepted_value is None
    assert versions == 2, "resolve must short-circuit before writing a new state"


@pytest.mark.asyncio
async def test_a_write_that_takes_the_term_out_closes_its_card(service) -> None:
    event = await _create_term_card(service, await _seed_state_with_llm_node(service, session_id=uuid4()))

    await _save_prompt_without_the_term(service, event.session_id)

    row, versions = _term_card_row_and_versions(service, event)
    assert (row.choice, row.accepted_value, versions) == ("superseded", None, 2)


@pytest.mark.asyncio
async def test_no_card_is_created_for_a_term_the_prompt_does_not_hold(service) -> None:
    node = _llm_node(prompt_template="No placeholder here at all.")
    state = await _seed_state_with_llm_node(service, session_id=uuid4(), node=node)

    with pytest.raises(
        InterpretationPlaceholderConsumedError, match=r"^create_pending_interpretation_event: .* no longer holds the reviewed term"
    ):
        await _create_term_card(service, state)

    assert await service.list_interpretation_events(state.session_id, status="all") == []


@pytest.mark.asyncio
async def test_resolve_prompt_template_review_survives_sibling_vague_term_bake(service) -> None:
    """Regression for elspeth-e51216d305.

    A node can carry both a pending ``vague_term`` and a pending
    ``llm_prompt_template`` review. Resolving the vague_term FIRST rewrites the
    rendered ``prompt_template``. The prompt-template review approves the prompt
    SKELETON, which ``prompt_structure_hash`` makes invariant under vague-term
    resolution — so accepting it afterward MUST still succeed. Before the fix it
    raised ``InterpretationPlaceholderConsumedError`` (mapped to a 422 "Stale
    review"), bricking the only remaining review card and stalling Turn 2b.
    """
    session_id = uuid4()
    rendered = "Rate pending interpretation this is."
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_vague_term_and_prompt_template_node(vague_draft="Innovative and creative"),
    )

    vague_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_vague",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    prompt_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_prompt_template",
            user_term="llm_prompt_template:llm_transform_1",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=rendered,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    # Resolve the vague_term first — this rewrites options.prompt_template.
    _resolved_vague, baked_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=vague_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )
    baked_node = next(n for n in baked_state.nodes if n["id"] == "llm_transform_1")
    assert baked_node["options"]["prompt_template"] == "Rate Innovative and creative this is."

    # The prompt-template review's frozen draft now differs from the rendered
    # text, but the skeleton is unchanged — accepting it must succeed.
    resolved_prompt, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=prompt_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
        reviewed_anchor=await reviewed_anchor_for(service, session_id, prompt_event.id),
    )

    assert resolved_prompt.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
    assert resolved_prompt.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    # No audit-semantic divergence: accept-as-drafted records the frozen
    # surfacing draft as accepted_value — identical to what the
    # prompt-template-first resolution order has always recorded (that order
    # also resolves with accepted_value == llm_draft == surfacing render). The
    # fix only lets the vague-term-first order reach the same record.
    assert resolved_prompt.accepted_value == rendered
    # The vague-term substitution survives (the prompt-template resolve only
    # stamps review metadata; it must not clobber the baked prompt).
    final_node = next(n for n in new_state.nodes if n["id"] == "llm_transform_1")
    assert final_node["options"]["prompt_template"] == "Rate Innovative and creative this is."
    reqs = final_node["options"][INTERPRETATION_REQUIREMENTS_KEY]
    pt_req = next(r for r in reqs if r["id"] == "prompt_template_review")
    assert pt_req["status"] == "resolved"


async def _surface_prompt_cards(service: SessionServiceImpl, session_id: UUID) -> None:
    """One canonical backend surfacing pass over the session's current head."""
    head = await service.get_current_state(session_id)
    assert head is not None
    async with _compose_operation(service, session_id) as context:
        await _auto_surface_prompt_template_reviews_for_state(
            state_from_record(head),
            sessions_service=service,
            session_id=str(session_id),
            current_state_id=str(head.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
            session_operation_context=context,
        )


def _prompt_cards_and_snapshots(service: SessionServiceImpl, session_id: UUID) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    with service._engine.begin() as conn:
        cards = conn.execute(
            select(interpretation_events_table.c.id, interpretation_events_table.c.choice)
            .where(
                interpretation_events_table.c.session_id == str(session_id),
                interpretation_events_table.c.kind == InterpretationKind.LLM_PROMPT_TEMPLATE.value,
            )
            .order_by(interpretation_events_table.c.created_at, interpretation_events_table.c.id)
        ).all()
        snapshots = conn.execute(
            select(prompt_review_snapshots_table.c.event_id, prompt_review_snapshots_table.c.anchor).where(
                prompt_review_snapshots_table.c.session_id == str(session_id)
            )
        ).all()
    return [(row.id, row.choice) for row in cards], sorted((row.event_id, row.anchor) for row in snapshots)


async def _a_card_with_replaced_ones(service: SessionServiceImpl, terms: Sequence[str | None]) -> UUID:
    """A session with one pending prompt card and one replaced review for each of ``terms``, newest first; None is the card's own term."""
    session_id = uuid4()
    await _seed_state_with_llm_node(
        service, session_id=session_id, node=_vague_term_and_prompt_template_node(vague_draft="Innovative and creative")
    )
    await _surface_prompt_cards(service, session_id)
    with service._engine.begin() as conn:
        card = conn.execute(select(interpretation_events_table)).mappings().one()
        for age, term in enumerate(terms, start=1):
            replaced_at = card["created_at"] - timedelta(minutes=age)
            conn.execute(
                insert(interpretation_events_table).values(
                    {
                        **card,
                        "id": str(UUID(int=age)),
                        "tool_call_id": f"call_{age}",
                        "user_term": card["user_term"] if term is None else term,
                        "choice": "superseded",
                        "created_at": replaced_at,
                        "resolved_at": replaced_at,
                    }
                )
            )
    return session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terms", "read"),
    [(["another term", None, None, None], [UUID(int=2)]), (["another term", "a third term"], [])],
    ids=["replaced ones of this term", "only of other terms"],
)
async def test_a_new_review_reads_only_the_newest_replaced_one_of_its_term(
    service, monkeypatch: pytest.MonkeyPatch, terms: list[str | None], read: list[UUID]
) -> None:
    """Every edit of a step leaves a replaced review with its whole draft; a new one reads one of them at most."""
    session_id = await _a_card_with_replaced_ones(service, terms)
    real_plan = _SessionPendingInterpretationPlanner.plan
    planned: list[UUID] = []
    reads_by_id: list[str] = []

    def note_what_was_read(command: Any, snapshot: Any, *args: Any, **kwargs: Any) -> Any:
        planned.extend(found.id for found in snapshot.superseded_events)
        return real_plan(command, snapshot, *args, **kwargs)

    def note_statement(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if "FROM interpretation_events" in statement and "WHERE interpretation_events.id " in statement and " AND " not in statement:
            reads_by_id.append(statement)

    monkeypatch.setattr(_SessionPendingInterpretationPlanner, "plan", staticmethod(note_what_was_read))
    engine_event.listen(service._engine, "before_cursor_execute", note_statement)
    try:
        await _surface_prompt_cards(service, session_id)
    finally:
        engine_event.remove(service._engine, "before_cursor_execute", note_statement)
    assert planned == read
    assert len(reads_by_id) == len(read)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["NULL", "X'ff'"])
async def test_a_replaced_review_whose_term_is_no_text_is_damage(service, stored: str) -> None:
    """The schema refuses such a row, so it is damaged; also behind a sound one of the same term."""
    session_id = await _a_card_with_replaced_ones(service, [None, None])
    with service._engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
        conn.exec_driver_sql(f"UPDATE interpretation_events SET user_term = {stored} WHERE id = '{UUID(int=2)}'")
        conn.commit()
        conn.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
    with pytest.raises(AuditIntegrityError, match="superseded review has malformed user_term"):
        await _surface_prompt_cards(service, session_id)


@pytest.mark.asyncio
async def test_inline_card_reissued_once_when_its_rendered_text_changes_then_reused(service) -> None:
    """No churn: a stale inline card is superseded and re-issued exactly once.

    Resolving a sibling vague term re-renders the inline ``prompt_template``
    under a pending prompt card, so its stored snapshot no longer shows what
    runs. The next surfacing pass supersedes it and issues ONE fresh card and
    snapshot; every later pass over the unchanged text reuses that card.
    """
    session_id = uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_vague_term_and_prompt_template_node(vague_draft="Innovative and creative"),
    )
    vague_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_vague",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Innovative and creative",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    await _surface_prompt_cards(service, session_id)
    cards, snapshots = _prompt_cards_and_snapshots(service, session_id)
    assert [choice for _id, choice in cards] == ["pending"]
    first_card = cards[0][0]
    first_anchor = await reviewed_anchor_for(service, session_id, UUID(first_card))
    assert snapshots == [(first_card, first_anchor)]

    # An unchanged pass before the bake already reuses the card.
    await _surface_prompt_cards(service, session_id)
    assert _prompt_cards_and_snapshots(service, session_id) == (cards, snapshots)

    _resolved, baked_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=vague_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )
    baked_node = next(n for n in baked_state.nodes if n["id"] == "llm_transform_1")
    assert baked_node["options"]["prompt_template"] == "Rate Innovative and creative this is."

    # Pass 1 after the bake: the stale card is superseded, ONE fresh card + snapshot.
    await _surface_prompt_cards(service, session_id)
    reissued_cards, reissued_snapshots = _prompt_cards_and_snapshots(service, session_id)
    assert dict(reissued_cards)[first_card] == "superseded"
    fresh = [card_id for card_id, choice in reissued_cards if choice == "pending"]
    assert len(reissued_cards) == 2 and len(fresh) == 1
    fresh_anchor = await reviewed_anchor_for(service, session_id, UUID(fresh[0]))
    assert fresh_anchor != first_anchor
    assert reissued_snapshots == sorted([(first_card, first_anchor), (fresh[0], fresh_anchor)])
    fresh_snapshot = await service.get_prompt_review_snapshot(session_id, UUID(fresh[0]))
    assert fresh_snapshot is not None
    assert fresh_snapshot["authored_surface"]["prompt_template"] == "Rate Innovative and creative this is."

    # Passes 2 and 3 over the unchanged text: no new event or snapshot, same ids.
    for _pass in range(2):
        await _surface_prompt_cards(service, session_id)
        assert _prompt_cards_and_snapshots(service, session_id) == (reissued_cards, reissued_snapshots)

    # The reused card is the one that approves.
    approved, _state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=UUID(fresh[0]),
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
        reviewed_anchor=fresh_anchor,
    )
    assert approved.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED


# --------------------------------------------------------------------------- #
# The prompt review snapshot freezes the parts skeleton, never slot values
# --------------------------------------------------------------------------- #


async def _structured_prompt_card(service: SessionServiceImpl) -> tuple[UUID, InterpretationEventRecord]:
    session_id = uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_vague_term_and_prompt_template_node(vague_draft="Innovative and creative"),
    )
    prompt_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_prompt_template",
            user_term="llm_prompt_template:llm_transform_1",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft="Rate pending interpretation this is.",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    return session_id, prompt_event


@pytest.mark.asyncio
async def test_structured_inline_card_snapshot_freezes_parts_skeleton_without_values(service) -> None:
    session_id, prompt_event = await _structured_prompt_card(service)

    snapshot = await service.get_prompt_review_snapshot(session_id, prompt_event.id)

    assert snapshot is not None
    surface = snapshot["authored_surface"]
    assert surface[PROMPT_TEMPLATE_PARTS_KEY] == [
        {"kind": "text", "text": "Rate "},
        {"kind": "interpretation_ref", "requirement_id": "cool"},
        {"kind": "text", "text": " this is."},
    ]
    # Only the slot linkage: no status, draft, accepted value or hash.
    assert surface[INTERPRETATION_REQUIREMENTS_KEY] == [{"id": "cool", "event_id": None, "user_term": "cool"}]
    assert "Innovative and creative" not in repr(surface[PROMPT_TEMPLATE_PARTS_KEY])
    assert "Innovative and creative" not in repr(surface[INTERPRETATION_REQUIREMENTS_KEY])
    assert snapshot["bindings"] == []
    assert snapshot["is_live_review"] is True


def _snapshot_of(options: dict[str, Any]) -> Any:
    from elspeth.web.sessions.prompt_file_review import resolve_prompt_review_snapshot

    snapshot = resolve_prompt_review_snapshot(
        session_id=UUID(int=7), node_id="llm_transform_1", options=options, read_blob=None, inline_when_unbound=True
    )
    assert snapshot is not None
    return snapshot


def test_review_anchor_binds_the_parts_skeleton_and_slot_linkage() -> None:
    base = deep_thaw(_vague_term_and_prompt_template_node()["options"])
    anchor = _snapshot_of(base).anchor

    changed_part = deep_thaw(base)
    changed_part[PROMPT_TEMPLATE_PARTS_KEY][2]["text"] = " this is, really."
    assert _snapshot_of(changed_part).anchor != anchor

    relinked = deep_thaw(base)
    relinked[INTERPRETATION_REQUIREMENTS_KEY][0]["event_id"] = str(uuid4())
    assert _snapshot_of(relinked).anchor != anchor

    # Slot values are outside the skeleton: a changed vague-term draft alone
    # does not move the anchor (the rendered prompt_template carries the text).
    redrafted = deep_thaw(base)
    redrafted[INTERPRETATION_REQUIREMENTS_KEY][0]["draft"] = "Something else entirely"
    assert _snapshot_of(redrafted).anchor == anchor


@pytest.mark.asyncio
async def test_legacy_snapshot_without_parts_still_verifies_serves_and_approves(service, engine) -> None:
    from elspeth.web.sessions.prompt_file_review import PROMPT_REVIEW_DOMAIN

    session_id, prompt_event = await _structured_prompt_card(service)
    with engine.begin() as conn:
        stored = conn.execute(
            select(prompt_review_snapshots_table).where(prompt_review_snapshots_table.c.event_id == str(prompt_event.id))
        ).one()
        legacy = dict(stored.snapshot_json)
        legacy["authored_surface"] = {
            key: value
            for key, value in legacy["authored_surface"].items()
            if key not in (PROMPT_TEMPLATE_PARTS_KEY, INTERPRETATION_REQUIREMENTS_KEY)
        }
        legacy["anchor"] = stable_hash(
            {
                "domain": PROMPT_REVIEW_DOMAIN,
                "node_id": legacy["node_id"],
                "authored_surface": legacy["authored_surface"],
                "bindings": [],
            }
        )
        conn.execute(prompt_review_snapshots_table.delete().where(prompt_review_snapshots_table.c.event_id == str(prompt_event.id)))
        conn.execute(
            insert(prompt_review_snapshots_table).values(
                event_id=stored.event_id,
                session_id=stored.session_id,
                anchor=legacy["anchor"],
                snapshot_json=legacy,
                created_at=stored.created_at,
            )
        )

    served = await service.get_prompt_review_snapshot(session_id, prompt_event.id)
    assert served is not None
    assert PROMPT_TEMPLATE_PARTS_KEY not in served["authored_surface"]
    assert served["anchor"] == legacy["anchor"]
    resolved, _state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=prompt_event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=served["anchor"],
    )
    assert resolved.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda s: s[PROMPT_TEMPLATE_PARTS_KEY][1].update(value="Innovative"), id="value-on-a-slot"),
        pytest.param(lambda s: s[INTERPRETATION_REQUIREMENTS_KEY][0].update(accepted_value="Innovative"), id="accepted-value"),
        pytest.param(lambda s: s.pop(INTERPRETATION_REQUIREMENTS_KEY), id="half-present"),
        pytest.param(lambda s: s[INTERPRETATION_REQUIREMENTS_KEY][0].update(id="other"), id="unlinked-slot"),
    ],
)
def test_snapshot_skeleton_refuses_any_slot_value_or_mismatch(tamper: Any) -> None:
    from elspeth.web.sessions.prompt_file_review import PROMPT_REVIEW_DOMAIN, verify_prompt_review_snapshot_payload

    payload = deep_thaw(_snapshot_of(deep_thaw(_vague_term_and_prompt_template_node()["options"])).payload())
    assert verify_prompt_review_snapshot_payload(deep_thaw(payload)).anchor == payload["anchor"]
    tamper(payload["authored_surface"])
    # Re-seal so only the skeleton check, not the anchor check, can refuse it.
    payload["anchor"] = stable_hash(
        {"domain": PROMPT_REVIEW_DOMAIN, "node_id": payload["node_id"], "authored_surface": payload["authored_surface"], "bindings": []}
    )
    with pytest.raises(AuditIntegrityError):
        verify_prompt_review_snapshot_payload(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_first", [False, True], ids=["criterion-first", "prompt-first"])
async def test_combined_scoring_criterion_amendment_survives_both_review_orders(service, prompt_first: bool) -> None:
    session_id = uuid4()
    draft = "Rate readability from 1 to 10: 1 is illegible, 5 requires effort, and 10 is easy to read."
    amended = "Rate readability from 0 to 4: 0 is illegible, 2 requires effort, and 4 is easy to read."
    prefix = "Apply this scoring rule: "
    suffix = "\nReply with the score and one reason."
    pending_prompt = prefix + "pending interpretation" + suffix
    node = _vague_term_and_prompt_template_node(vague_term="readable", vague_draft=draft)
    node["options"]["prompt_template"] = pending_prompt
    node["options"][PROMPT_TEMPLATE_PARTS_KEY] = [
        {"kind": "text", "text": prefix},
        {"kind": "interpretation_ref", "requirement_id": "readable"},
        {"kind": "text", "text": suffix},
    ]
    node["options"][INTERPRETATION_REQUIREMENTS_KEY][1]["draft"] = pending_prompt
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=node)
    criterion_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_readability",
            user_term="readable",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft=draft,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    prompt_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_readability_prompt",
            user_term="llm_prompt_template:llm_transform_1",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=pending_prompt,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    ordered_events = (prompt_event, criterion_event) if prompt_first else (criterion_event, prompt_event)
    for event in ordered_events:
        is_criterion = event.id == criterion_event.id
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED if is_criterion else InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=amended if is_criterion else None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
            **await reviewed_anchor_kwargs(service, session_id, event.id, event.kind),
        )

    reloaded = await service.get_current_state(session_id)
    assert reloaded is not None
    final_node = next(node for node in reloaded.nodes if node["id"] == "llm_transform_1")
    options = final_node["options"]
    expected_prompt = prefix + amended + suffix
    assert options["prompt_template"] == expected_prompt
    assert draft not in options["prompt_template"]
    assert "1 to 10" not in options["prompt_template"]
    assert options["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash(prompt_template=expected_prompt, system_prompt=None)
    requirements = {requirement["id"]: requirement for requirement in options[INTERPRETATION_REQUIREMENTS_KEY]}
    assert requirements["readable"]["status"] == "resolved"
    assert requirements["readable"]["accepted_value"] == amended
    assert requirements["readable"]["resolved_prompt_template_hash"] == stable_hash(amended)
    assert requirements["prompt_template_review"]["status"] == "resolved"
    events = {event.id: event for event in await service.list_interpretation_events(session_id, status="all")}
    assert events[criterion_event.id].choice is InterpretationChoice.AMENDED
    assert events[criterion_event.id].accepted_value == amended
    assert events[prompt_event.id].choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
    assert events[prompt_event.id].accepted_value == pending_prompt


@pytest.mark.asyncio
async def test_resolve_prompt_template_review_still_rejects_genuine_skeleton_edit(service) -> None:
    """The relaxed gate must still reject a GENUINE structural edit.

    Loosening the acceptance gate from rendered-text equality to skeleton
    equality must not blind it to a real change in the LLM-authored prompt
    structure (a re-pointed slot or edited fixed text). Here the live node's
    prompt parts no longer match the surfacing skeleton the user reviewed, so
    accepting the stale prompt-template review must still raise.
    """
    session_id = uuid4()
    rendered = "Rate pending interpretation this is."
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_vague_term_and_prompt_template_node(),
    )
    prompt_event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_prompt_template",
            user_term="llm_prompt_template:llm_transform_1",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=rendered,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    # Genuine structural edit: replace the node with a different prompt skeleton
    # (extra fixed text) at a new live version, simulating a real prompt edit
    # between surfacing and resolve.
    edited_node = _vague_term_and_prompt_template_node()
    edited_node["options"]["prompt_template"] = "Rate pending interpretation this is. EXTRA."
    edited_node["options"][PROMPT_TEMPLATE_PARTS_KEY] = [
        {"kind": "text", "text": "Rate "},
        {"kind": "interpretation_ref", "requirement_id": "cool"},
        {"kind": "text", "text": " this is. EXTRA."},
    ]
    await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[edited_node],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    with pytest.raises(
        InterpretationPlaceholderConsumedError,
        match=r"skeleton no longer matches",
    ):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=prompt_event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
            reviewed_anchor=await reviewed_anchor_for(service, session_id, prompt_event.id),
        )


# --------------------------------------------------------------------------- #
# list_interpretation_events
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_08_list_status_pending_filters_to_pending_only(service) -> None:
    """Spec test 8: status='pending' returns only pending rows."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    # Two pending events on distinct review sites.
    e_pending = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_pending",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="cool def",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    second_node = _llm_node(
        node_id="llm_transform_2",
        user_term="warm",
    )
    second_state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=[_llm_node(), second_node],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    e_to_resolve = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=second_state.id,
            affected_node_id="llm_transform_2",
            tool_call_id="call_resolved",
            user_term="warm",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="warm def",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=e_to_resolve.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    pending = await service.list_interpretation_events(session_id, status="pending")
    assert [e.id for e in pending] == [e_pending.id]


@pytest.mark.asyncio
async def test_09_list_status_all_returns_all_rows(service) -> None:
    """Spec test 9: status='all' returns every row for the session."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    e1 = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_1",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="d1",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    e2 = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_2",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="d2",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=e2.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert {e.id for e in rows} == {e1.id, e2.id}


@pytest.mark.asyncio
async def test_display_keeps_approvals_on_both_sides_of_damaged_evidence(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    rows = [
        _interpretation_row(
            session_id=str(session_id), composition_state_id=str(state.id), tool_call_id=f"call-{i}", approved_prompt_artifact_hash=None
        )
        for i in range(4)
    ]
    rows[1].resolved_at = literal("invalid")
    rows[2].id = "invalid-uuid"
    with service._engine.begin() as conn:
        for row in rows:
            conn.execute(insert(interpretation_events_table).values(**vars(row)))
    with pytest.raises(ValueError):
        await service.list_interpretation_events(session_id, status="all")
    display = await service.list_interpretation_events(session_id, published_only=True)
    assert isinstance(display, PublishedInterpretations)
    assert set(display.omitted_ids) == {rows[1].id, rows[2].id}
    assert {str(event.id) for event in display} == {rows[0].id, rows[3].id}


@pytest.mark.asyncio
async def test_display_requires_intact_pending_card(service: SessionServiceImpl) -> None:
    session_id = uuid4()
    card = await _create_term_card(service, await _seed_state_with_llm_node(service, session_id=session_id))
    with service._engine.begin() as conn:
        conn.exec_driver_sql("UPDATE interpretation_events SET created_at='invalid' WHERE id=?", (str(card.id),))
    with pytest.raises(AuditIntegrityError):
        await service.list_interpretation_events(session_id, published_only=True)


# --------------------------------------------------------------------------- #
# record_session_interpretation_opt_out
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_10_opt_out_writes_event_and_sets_session_boolean_no_proposal_event(service) -> None:
    """Spec test 10: opt-out atomicity + proposal_events regression guard.

    Asserts:
      * an interpretation_events row exists with choice='opted_out',
        interpretation_source='auto_interpreted_opt_out', resolved_at set,
        all nullable interpretation fields NULL;
      * sessions.interpretation_review_disabled is true;
      * proposal_events row count for the session is unchanged across the
        call (delta-guard against the prior proposal_events routing).
    """
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
        before_count = conn.execute(select(proposal_events_table).where(proposal_events_table.c.session_id == str(session_id))).fetchall()

    async with _compose_operation(service, session_id) as context:
        event = await service.record_session_interpretation_opt_out(
            session_id=session_id,
            actor="user:alice",
            session_operation_context=context,
        )

    assert event.choice is InterpretationChoice.OPTED_OUT
    assert event.interpretation_source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT
    assert event.resolved_at is not None
    assert event.composition_state_id is None
    assert event.affected_node_id is None
    assert event.tool_call_id is None
    assert event.user_term is None
    assert event.kind is None
    assert event.llm_draft is None
    assert event.accepted_value is None
    assert event.model_identifier is None
    assert event.model_version is None
    assert event.provider is None
    assert event.composer_skill_hash is None
    assert event.arguments_hash is None

    with service._engine.begin() as conn:
        session_row = conn.execute(select(sessions_table).where(sessions_table.c.id == str(session_id))).one()
        assert session_row.interpretation_review_disabled is True

        after_count = conn.execute(select(proposal_events_table).where(proposal_events_table.c.session_id == str(session_id))).fetchall()
    assert len(after_count) == len(before_count), "record_session_interpretation_opt_out must NOT write to proposal_events"


@pytest.mark.asyncio
async def test_10b_opt_out_is_idempotent(service) -> None:
    """F-29: second call returns the existing opt-out row, no duplicate insert."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    async with _compose_operation(service, session_id) as context:
        first = await service.record_session_interpretation_opt_out(
            session_id=session_id,
            actor="user:alice",
            session_operation_context=context,
        )
        second = await service.record_session_interpretation_opt_out(
            session_id=session_id,
            actor="user:alice",
            session_operation_context=context,
        )

    assert first.id == second.id
    assert first.resolved_at == second.resolved_at

    with service._engine.begin() as conn:
        rows = conn.execute(
            select(interpretation_events_table).where(interpretation_events_table.c.session_id == str(session_id))
        ).fetchall()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_pending_after_session_opt_out_writes_surface_specific_audit_rows(service) -> None:
    """Opt-out suppresses human review but still records each reviewed surface."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=_llm_generated_source(),
            nodes=[
                _llm_node(node_id="rate_node", user_term="cool"),
                _prompt_template_review_node(node_id="identify_colour"),
                _pipeline_decision_review_node(node_id="drop_raw_html"),
            ],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    async with _compose_operation(service, session_id) as context:
        marker = await service.record_session_interpretation_opt_out(
            session_id=session_id,
            actor="user:alice",
            session_operation_context=context,
        )

    requests = [
        (InterpretationKind.INVENTED_SOURCE, SOURCE_COMPONENT_ID, "inline_source_url_list", "https://example.gov.au"),
        (InterpretationKind.VAGUE_TERM, "rate_node", "cool", "A draft definition"),
        (
            InterpretationKind.LLM_PROMPT_TEMPLATE,
            "identify_colour",
            "llm_prompt_template:identify_colour",
            "Read {{ row.html }} and return JSON.",
        ),
        (
            InterpretationKind.PIPELINE_DECISION,
            "drop_raw_html",
            "drop_raw_html_fields",
            "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
        ),
    ]
    head_id = state.id
    for index, (kind, affected_node_id, user_term, llm_draft) in enumerate(requests):
        written = await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=head_id,
            affected_node_id=affected_node_id,
            tool_call_id=f"call_after_opt_out_{index}",
            user_term=user_term,
            kind=kind,
            llm_draft=llm_draft,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
        # Each decision writes a draft, and the next one is taken on that draft.
        assert written.decided_on is not None
        assert written.decided_on.id == head_id
        head_id = (await service.get_current_state(session_id)).id
        event = written.event
        assert event.id != marker.id
        assert event.choice is InterpretationChoice.OPTED_OUT
        assert event.interpretation_source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT
        assert event.kind is kind
        assert event.accepted_value == llm_draft
        assert event.arguments_hash is not None
        assert event.hash_domain_version == "v2"
        if kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            assert event.approved_prompt_artifact_hash == approved_prompt_artifact_hash(prompt_template=llm_draft, system_prompt=None)
        elif kind is InterpretationKind.VAGUE_TERM:
            assert event.approved_prompt_artifact_hash == approved_prompt_artifact_hash(
                prompt_template=f"Rate how {llm_draft} this is.", system_prompt=None
            )
        else:
            assert event.approved_prompt_artifact_hash is None

    pending_rows = await service.list_interpretation_events(session_id, status="pending")
    all_rows = await service.list_interpretation_events(session_id, status="all")
    assert pending_rows == []
    assert all_rows[0].id == marker.id
    surface_rows = [row for row in all_rows if row.kind is not None]
    assert [row.kind for row in surface_rows] == [
        InterpretationKind.INVENTED_SOURCE,
        InterpretationKind.VAGUE_TERM,
        InterpretationKind.LLM_PROMPT_TEMPLATE,
        InterpretationKind.PIPELINE_DECISION,
    ]

    with service._engine.begin() as conn:
        latest_state_row = conn.execute(
            select(composition_states_table)
            .where(composition_states_table.c.session_id == str(session_id))
            .order_by(composition_states_table.c.version.desc())
            .limit(1)
        ).one()
    latest_state = state_from_record(service._row_to_state_record(latest_state_row))
    materialized = materialize_state_for_execution(latest_state)

    assert isinstance(materialized, InterpretationReviewPending)
    assert len(materialized.sites) == 1
    assert materialized.sites[0].component_id == "rate_node"
    assert materialized.sites[0].kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    assert latest_state.sources is not None
    source_options = latest_state.sources[SOURCE_COMPONENT_ID].options
    source_requirement = source_options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert source_requirement["status"] == "resolved"
    assert source_requirement["accepted_value"] == "https://example.gov.au"
    assert source_options[SOURCE_AUTHORING_KEY]["review_event_id"] == str(surface_rows[0].id)

    prompt_node = next(node for node in latest_state.nodes if node.id == "identify_colour")
    prompt_requirement = prompt_node.options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert prompt_requirement["status"] == "resolved"
    assert prompt_requirement["accepted_value"] == "Read {{ row.html }} and return JSON."
    assert prompt_node.options["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash(
        prompt_template="Read {{ row.html }} and return JSON.", system_prompt=None
    )

    cleanup_node = next(node for node in latest_state.nodes if node.id == "drop_raw_html")
    cleanup_requirement = cleanup_node.options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert cleanup_requirement["status"] == "resolved"
    assert cleanup_requirement["accepted_value"] == "Drop the scraped raw HTML and fingerprint fields before saving the JSON output."
    assert cleanup_requirement["accepted_artifact_hash"] is not None


@pytest.mark.asyncio
async def test_create_pending_pipeline_decision_rejects_raw_html_mapping_preservation(service) -> None:
    """The review card cannot claim raw-HTML cleanup while preserving raw fields."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    cleanup_node = _pipeline_decision_review_node(node_id="drop_raw_html")
    cleanup_node["options"]["mapping"] = {
        "url": "url",
        "content": "content",
        "content_fingerprint": "content_fingerprint",
        "primary_colours": "primary_colours",
    }
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[_web_scrape_node(content_field="content", fingerprint_field="content_fingerprint"), cleanup_node],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    with pytest.raises(ValueError, match="preserves raw HTML/fingerprint field"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="drop_raw_html",
            tool_call_id="call_bad_raw_cleanup",
            user_term="drop_raw_html_fields",
            kind=InterpretationKind.PIPELINE_DECISION,
            llm_draft="Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )


@pytest.mark.asyncio
async def test_create_pending_pipeline_decision_rejects_custom_raw_field_preservation(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    cleanup_node = _pipeline_decision_review_node(node_id="drop_raw_html")
    cleanup_node["input"] = "scored_rows"
    cleanup_node["options"]["mapping"] = {
        "url": "url",
        "page_body": "page_body",
        "page_hash": "page_hash",
        "primary_colours": "primary_colours",
    }
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[
                _web_scrape_node(content_field="page_body", fingerprint_field="page_hash"),
                cleanup_node,
            ],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    with pytest.raises(ValueError, match=r"page_body|page_hash"):
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="drop_raw_html",
            tool_call_id="call_bad_custom_raw_cleanup",
            user_term="drop_raw_html_fields",
            kind=InterpretationKind.PIPELINE_DECISION,
            llm_draft="Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )


@pytest.mark.asyncio
async def test_resolve_pipeline_decision_rejects_custom_raw_field_preservation(service) -> None:
    session_id = uuid4()
    event_id = uuid4()
    now = datetime.now(UTC)
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    cleanup_node = _pipeline_decision_review_node(node_id="drop_raw_html")
    cleanup_node["input"] = "scored_rows"
    cleanup_node["options"]["mapping"] = {
        "url": "url",
        "page_body": "page_body",
        "page_hash": "page_hash",
        "primary_colours": "primary_colours",
    }
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[
                _web_scrape_node(content_field="page_body", fingerprint_field="page_hash"),
                cleanup_node,
            ],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    with service._engine.begin() as conn:
        conn.execute(
            insert(interpretation_events_table).values(
                id=str(event_id),
                session_id=str(session_id),
                composition_state_id=str(state.id),
                affected_node_id="drop_raw_html",
                tool_call_id="call_pending_custom_raw_cleanup",
                user_term="drop_raw_html_fields",
                kind=InterpretationKind.PIPELINE_DECISION.value,
                llm_draft="Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
                accepted_value=None,
                choice=InterpretationChoice.PENDING.value,
                created_at=now,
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

    with pytest.raises(InterpretationDecisionValuesMissingError) as caught:
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event_id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
        )
    assert "Step 'drop_raw_html'" in str(caught.value)
    assert 'Remove "page_body", "page_hash"' in str(caught.value)
    assert "primary_colours" not in str(caught.value)
    assert [event.id for event in await service.list_interpretation_events(session_id, status="pending")] == [event_id]
    assert await service.get_current_state(session_id) == state


@pytest.mark.asyncio
async def test_create_pending_interpretation_event_is_idempotent_for_same_pending_site(service) -> None:
    """Repeated review-tool calls for the same pending site return the existing row."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[_pipeline_decision_review_node(node_id="drop_raw_html")],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    kwargs = {
        "session_id": session_id,
        "composition_state_id": state.id,
        "affected_node_id": "drop_raw_html",
        "user_term": "drop_raw_html_fields",
        "kind": InterpretationKind.PIPELINE_DECISION,
        "llm_draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
    }

    first = (await service.create_pending_interpretation_event(tool_call_id="call_first", **kwargs)).event
    second = (await service.create_pending_interpretation_event(tool_call_id="call_second", **kwargs)).event

    assert second.id == first.id
    assert second.tool_call_id == "call_first"
    rows = await service.list_interpretation_events(session_id, status="all")
    assert len(rows) == 1
    assert rows[0].id == first.id


@pytest.mark.asyncio
async def test_create_pending_pipeline_decision_is_idempotent_across_state_versions(service) -> None:
    """A later state version must not create a duplicate card for the same pending decision."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    first_state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[_pipeline_decision_review_node(node_id="drop_raw_html")],
            metadata_={"name": "Phase 5b Test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )
    second_state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            source=None,
            nodes=[_pipeline_decision_review_node(node_id="drop_raw_html")],
            outputs=[
                {"name": "clean_rows", "plugin": "json", "options": {"schema": {"mode": "observed"}}, "on_write_failure": "discard"},
            ],
            metadata_={"name": "Phase 5b Test", "description": "second version"},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    kwargs = {
        "session_id": session_id,
        "affected_node_id": "drop_raw_html",
        "user_term": "drop_raw_html_fields",
        "kind": InterpretationKind.PIPELINE_DECISION,
        "llm_draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
    }

    first = (
        await service.create_pending_interpretation_event(
            composition_state_id=first_state.id,
            tool_call_id="call_first",
            **kwargs,
        )
    ).event
    second = (
        await service.create_pending_interpretation_event(
            composition_state_id=second_state.id,
            tool_call_id="call_second",
            **kwargs,
        )
    ).event

    assert second.id == first.id
    assert second.composition_state_id == first_state.id
    rows = await service.list_interpretation_events(session_id, status="all")
    assert len(rows) == 1
    assert rows[0].id == first.id


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged", ["output", "step"])
async def test_a_decision_about_a_draft_that_cannot_be_read_fails_that_call_only(service: SessionServiceImpl, damaged: str) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    node = _pipeline_decision_review_node(node_id="drop_raw_html")
    output = {"name": "clean_rows", "plugin": "json", "options": {"schema": {"mode": "observed"}}, "on_write_failure": "discard"}

    async def ask(nodes: list[dict[str, Any]], outputs: list[dict[str, Any]]) -> PendingInterpretationCreationResult:
        draft = CompositionStateData(
            source=None, nodes=nodes, outputs=outputs, metadata_={"name": "Phase 5b Test", "description": ""}, is_valid=True
        )
        state = await _save_composition_state(service, session_id, draft, provenance="tool_call")
        async with _compose_operation(service, session_id) as context:
            return await service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=state.id,
                affected_node_id="drop_raw_html",
                tool_call_id="call_decision",
                user_term="drop_raw_html_fields",
                kind=InterpretationKind.PIPELINE_DECISION,
                llm_draft="Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
                model_identifier="anthropic/claude-opus-4-7",
                model_version="2026-05-01",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )

    without = {"output": "on_write_failure", "step": "node_type"}[damaged]
    kept = {key: value for key, value in (output if damaged == "output" else node).items() if key != without}
    with pytest.raises(AuditIntegrityError, match="cannot be restored"):
        await ask([node] if damaged == "output" else [kept], [kept] if damaged == "output" else [output])

    assert await service.list_interpretation_events(session_id, status="all") == []
    created = await ask([node], [output])
    assert created.produced_state is None
    assert [row.id for row in await service.list_interpretation_events(session_id, status="all")] == [created.event.id]


@pytest.mark.asyncio
async def test_record_auto_interpreted_no_surfaces_carries_kind(service) -> None:
    """Rate-cap no-surface rows still record the closed interpretation kind."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    async with _compose_operation(service, session_id) as context:
        event = await service.record_auto_interpreted_no_surfaces_event(
            tool_call_id="call_rate_capped",
            session_id=session_id,
            actor="composer-llm",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
            session_operation_context=context,
        )

    assert event.choice is InterpretationChoice.OPTED_OUT
    assert event.interpretation_source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES
    assert event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    assert event.tool_call_id == "call_rate_capped"
    assert event.arguments_hash is None
    assert event.hash_domain_version is None


@pytest.mark.asyncio
async def test_rate_cap_refuses_blank_call_id_before_insert(service) -> None:
    """coordination/repository.py:1671 checks the rate-capped call before emitting its event."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    async with _compose_operation(service, session_id) as context:
        with pytest.raises(AuditIntegrityError, match="Rate-cap event requires its tool call identity"):
            await service.record_auto_interpreted_no_surfaces_event(
                tool_call_id="  ",
                session_id=session_id,
                actor="composer-llm",
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                model_identifier="model",
                model_version="v1",
                provider="test",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
    assert await service.list_interpretation_events(session_id, status="all") == []


@pytest.mark.asyncio
async def test_record_auto_interpreted_no_surfaces_requires_explicit_kind(service) -> None:
    """Rate-cap audit rows require the caller's explicit interpretation class."""
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))

    async with _compose_operation(service, session_id) as context:
        with pytest.raises(TypeError, match="kind"):
            await service.record_auto_interpreted_no_surfaces_event(
                tool_call_id="call_rate_capped",
                session_id=session_id,
                actor="composer-llm",
                model_identifier="anthropic/claude-opus-4-7",
                model_version="2026-05-01",
                provider="anthropic",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )

    rows = await service.list_interpretation_events(session_id, status="all")
    assert rows == []


@pytest.mark.asyncio
async def test_opt_out_rejects_wrong_kind_and_cross_session_contexts(service) -> None:
    target_session_id = uuid4()
    foreign_session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(target_session_id))
        _insert_session(conn, str(foreign_session_id))

    foreign_context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=foreign_session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    wrong_kind_context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=target_session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        for context in (foreign_context, wrong_kind_context):
            with pytest.raises(SessionOperationFenceLost):
                await service.record_session_interpretation_opt_out(
                    session_id=target_session_id,
                    actor="user:alice",
                    session_operation_context=context,
                )
    finally:
        await service._run_sync(service.session_operation_authority.release, foreign_context)
        await service._run_sync(service.session_operation_authority.release, wrong_kind_context)

    with service._engine.connect() as conn:
        assert (
            conn.execute(
                select(sessions_table.c.interpretation_review_disabled).where(sessions_table.c.id == str(target_session_id))
            ).scalar_one()
            is False
        )
        assert (
            conn.execute(
                select(interpretation_events_table.c.id).where(interpretation_events_table.c.session_id == str(target_session_id))
            ).all()
            == []
        )


@pytest.mark.asyncio
async def test_no_surfaces_rejects_released_and_taken_over_contexts(service) -> None:
    session_id = uuid4()
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )

    kwargs = {
        "session_id": session_id,
        "actor": "composer-llm",
        "kind": InterpretationKind.VAGUE_TERM,
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
    }
    await service._run_sync(service.session_operation_authority.release, context)
    with pytest.raises(SessionOperationFenceLost):
        await service.record_auto_interpreted_no_surfaces_event(
            tool_call_id="call_rate_capped",
            **kwargs,
            session_operation_context=context,
        )

    current = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    with service._engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(session_id))
            .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
        )
    replacement = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        with pytest.raises(SessionOperationFenceLost):
            await service.record_auto_interpreted_no_surfaces_event(
                tool_call_id="call_rate_capped",
                **kwargs,
                session_operation_context=current,
            )
    finally:
        await service._run_sync(service.session_operation_authority.release, replacement)

    assert await service.list_interpretation_events(session_id, status="all") == []


# --------------------------------------------------------------------------- #
# _patch_llm_transform_prompt — direct-helper unit tests
# --------------------------------------------------------------------------- #


def _state_with_node(node: dict) -> CompositionStateRecord:
    """Return a CompositionStateRecord shell carrying one node for helper tests."""
    return CompositionStateRecord(
        id=uuid4(),
        session_id=uuid4(),
        version=1,
        source=None,
        nodes=[node],
        edges=None,
        outputs=None,
        metadata_=None,
        is_valid=True,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
        composer_meta=None,
    )


def _interpretation_row(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": str(uuid4()),
        "session_id": str(uuid4()),
        "composition_state_id": str(uuid4()),
        "affected_node_id": "llm_transform_1",
        "tool_call_id": "tool-call-abc",
        "user_term": "cool",
        "kind": "vague_term",
        "llm_draft": "A draft definition of cool",
        "accepted_value": "A draft definition of cool",
        "choice": "accepted_as_drafted",
        "created_at": datetime.now(UTC),
        "resolved_at": datetime.now(UTC),
        "actor": "user:alice",
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
        "arguments_hash": "b" * 64,
        "hash_domain_version": "v2",
        "interpretation_source": "user_approved",
        "surface_origin": "composer_llm",
        "runtime_model_identifier_at_resolve": "anthropic/claude-opus-4-7",
        "runtime_model_version_at_resolve": "2026-05-01",
        "approved_prompt_artifact_hash": "c" * 64,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_interpretation_row_conversion_rejects_empty_composition_state_id_as_bad_uuid() -> None:
    """Tier-1 empty-string corruption must reach UUID parsing, not become None."""
    row = _interpretation_row(composition_state_id="")
    with pytest.raises(ValueError, match=r"badly formed|UUID|hexadecimal"):
        interpretation_event_record_from_row(row)


def test_11_patch_helper_rejects_multiple_placeholders() -> None:
    """Spec test 11: placeholder appears >1 time ⇒ raise."""
    state = _state_with_node(_llm_node(prompt_template="{{interpretation:cool}} and {{interpretation:cool}} again."))
    with pytest.raises(ValueError, match=r"more than once|multiple|appears"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="Innovative",
        )


def test_12_patch_helper_accepts_system_text() -> None:
    state = _state_with_node(_llm_node(prompt_template="System: {{interpretation:cool}}"))
    nodes = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative",
    )
    assert nodes[0]["options"]["prompt_template"] == "System: Innovative"


def test_13_patch_helper_accepts_role_text() -> None:
    state = _state_with_node(_llm_node(prompt_template="Role: {{interpretation:cool}}"))
    nodes = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative",
    )
    assert nodes[0]["options"]["prompt_template"] == "Role: Innovative"


def test_13b_patch_helper_accepts_instructions_text() -> None:
    state = _state_with_node(_llm_node(prompt_template="Instructions: {{interpretation:cool}}"))
    nodes = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative",
    )
    assert nodes[0]["options"]["prompt_template"] == "Instructions: Innovative"


def test_14_patch_helper_succeeds_on_clean_template() -> None:
    """Spec test 14: clean template with one placeholder in normal body position."""
    state = _state_with_node(_llm_node(prompt_template="Rate how {{interpretation:cool}} this is."))
    nodes_out = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative and creative",
    )
    nodes_list = list(nodes_out)
    assert len(nodes_list) == 1
    patched = nodes_list[0]
    # The patched template lives in ``options.prompt_template`` so it lands
    # on ``NodeSpec.options`` after ``state_from_record`` and reaches the
    # runtime YAML through ``generate_pipeline_dict``. See Phase 5b Task 9.
    patched_template = patched["options"]["prompt_template"]
    assert "{{interpretation:cool}}" not in patched_template
    assert "Innovative and creative" in patched_template
    # The other surrounding text is preserved verbatim.
    assert patched_template == "Rate how Innovative and creative this is."
    # Production node discriminator unchanged.
    assert patched["id"] == "llm_transform_1"
    assert patched["node_type"] == "transform"
    assert patched["plugin"] == "llm"
    assert "kind" not in patched


def test_15_patch_helper_legacy_placeholder_resolves_with_autostaged_nonvague_requirements() -> None:
    """Regression: the production hello-world shape resolves via the legacy path.

    Every LLM node carries auto-staged ``llm_prompt_template`` and
    ``llm_model_choice`` requirements, so ``interpretation_requirements`` is
    non-empty even when the vague term is wired only by a legacy
    ``{{interpretation:cool}}`` placeholder. The resolver must fall back to the
    placeholder path for the vague term rather than demanding
    ``prompt_template_parts`` — the exact omission that 422'd the composer.
    """
    node = _llm_node(prompt_template="Rate how {{interpretation:cool}} this is.")
    node["options"]["interpretation_requirements"] = [
        _pending_interpretation_requirement(
            requirement_id="prompt_template_review:llm_transform_1",
            kind=InterpretationKind("llm_prompt_template"),
            user_term="llm_prompt_template:llm_transform_1",
            draft="Review",
        ),
        _pending_interpretation_requirement(
            requirement_id="model_choice_review:llm_transform_1",
            kind=InterpretationKind("llm_model_choice"),
            user_term="llm_model_choice:llm_transform_1",
            draft="Review",
        ),
    ]
    state = _state_with_node(node)

    nodes_out = list(
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="Innovative and creative",
        )
    )

    assert nodes_out[0]["options"]["prompt_template"] == "Rate how Innovative and creative this is."


def test_16_patch_helper_structured_requirement_without_ref_part_raises() -> None:
    """Backstop: a matched vague_term requirement with no interpretation_ref part
    would silently drop the accepted value from the rendered prompt — a resolved
    review whose decision never reaches the runtime. The resolver must raise.
    """
    node = _llm_node(prompt_template="Rate this row.")
    node["options"]["prompt_template_parts"] = [{"kind": "text", "text": "Rate this row."}]
    node["options"]["interpretation_requirements"] = [
        _pending_interpretation_requirement(
            requirement_id="cool", kind=InterpretationKind.VAGUE_TERM, user_term="cool", draft="well-designed"
        )
    ]
    state = _state_with_node(node)

    with pytest.raises(ValueError, match=r"interpretation_ref|silently dropped"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="Innovative",
        )


def test_patch_helper_resolves_structured_requirement_without_legacy_placeholder() -> None:
    state = _state_with_node(_structured_llm_node())

    nodes_out = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative and creative",
    )

    patched = next(iter(nodes_out))
    patched_options = patched["options"]
    patched_template = patched_options["prompt_template"]
    requirement = patched_options[INTERPRETATION_REQUIREMENTS_KEY][0]

    assert "{{interpretation:cool}}" not in patched_template
    assert patched_template == "Rate Innovative and creative this is."
    assert requirement["status"] == "resolved"
    assert requirement["accepted_value"] == "Innovative and creative"
    assert requirement["resolved_prompt_template_hash"] == stable_hash("Innovative and creative")


def test_patch_helper_sequential_vague_resolutions_keep_per_requirement_value_hashes() -> None:
    """Resolving a second vague term must not strand the first requirement's hash.

    Each resolved requirement's ``resolved_prompt_template_hash`` attests its
    own accepted value (sibling-resolution invariant), while the node-level
    ``options.approved_prompt_artifact_hash`` tracks the full rendered prompt.
    Storing the full-render hash on the requirement froze the first-resolved
    requirement at a partial render, so reconciliation flagged permanent
    hash-drift once any second term resolved.
    """
    node = _structured_llm_node()
    node["options"][PROMPT_TEMPLATE_PARTS_KEY] = [
        {"kind": "text", "text": "Rate "},
        {"kind": "interpretation_ref", "requirement_id": "cool"},
        {"kind": "text", "text": " and "},
        {"kind": "interpretation_ref", "requirement_id": "fast"},
        {"kind": "text", "text": " this is."},
    ]
    node["options"][INTERPRETATION_REQUIREMENTS_KEY].append(
        _pending_interpretation_requirement(
            requirement_id="fast", kind=InterpretationKind.VAGUE_TERM, user_term="fast", draft="A draft of fast"
        )
    )

    first_pass = _patch_llm_transform_prompt(
        _state_with_node(node),
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="modern",
    )
    second_pass = _patch_llm_transform_prompt(
        _state_with_node(dict(next(iter(first_pass)))),
        affected_node_id="llm_transform_1",
        user_term="fast",
        accepted_value="quick",
    )

    options = next(iter(second_pass))["options"]
    requirements = {requirement["id"]: requirement for requirement in options[INTERPRETATION_REQUIREMENTS_KEY]}
    assert options["prompt_template"] == "Rate modern and quick this is."
    assert options["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash(
        prompt_template="Rate modern and quick this is.", system_prompt=None
    )
    assert requirements["cool"]["resolved_prompt_template_hash"] == stable_hash("modern")
    assert requirements["fast"]["resolved_prompt_template_hash"] == stable_hash("quick")


def test_patch_helper_accepts_whitespace_tolerant_placeholder() -> None:
    """Resolve accepts the same whitespace placeholder form as staging."""
    state = _state_with_node(_llm_node(prompt_template="Rate how {{ interpretation : cool }} this is."))
    nodes_out = _patch_llm_transform_prompt(
        state,
        affected_node_id="llm_transform_1",
        user_term="cool",
        accepted_value="Innovative and creative",
    )
    patched = next(iter(nodes_out))
    patched_template = patched["options"]["prompt_template"]
    assert "{{ interpretation : cool }}" not in patched_template
    assert patched_template == "Rate how Innovative and creative this is."


def test_patch_helper_rejects_missing_node() -> None:
    """Helper-contract guard: node not in state.nodes ⇒ raise (covers writer-boundary parity)."""
    state = _state_with_node(_llm_node(node_id="llm_transform_1"))
    with pytest.raises(ValueError, match=r"not present|missing|node"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="missing-node",
            user_term="cool",
            accepted_value="x",
        )


def test_patch_helper_rejects_legacy_kind_only_llm_shape() -> None:
    """Helper-contract guard: private ``kind`` fixtures are not accepted."""
    state = _state_with_node(
        {
            "id": "llm_transform_1",
            "kind": "llm",
            "options": {"prompt_template": "Rate how {{interpretation:cool}} this is."},
        }
    )
    with pytest.raises(ValueError, match=r"node_type|plugin|LLM discriminator"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="x",
        )


def test_patch_helper_rejects_non_llm_production_shape() -> None:
    """Helper-contract guard: production node shape with plugin != 'llm' raises."""
    state = _state_with_node(
        {
            "id": "csv_source_1",
            "node_type": "source",
            "plugin": "csv",
            "options": {},
        }
    )
    with pytest.raises(ValueError, match=r"llm|plugin|node_type"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="csv_source_1",
            user_term="cool",
            accepted_value="x",
        )


def test_patch_helper_rejects_missing_prompt_template() -> None:
    """Helper-contract guard: no options.prompt_template field ⇒ raise."""
    state = _state_with_node(
        {
            "id": "llm_transform_1",
            "node_type": "transform",
            "plugin": "llm",
            "options": {},
        }
    )
    with pytest.raises(ValueError, match="prompt_template"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="x",
        )


def test_patch_helper_rejects_missing_options() -> None:
    """Helper-contract guard: no options mapping at all ⇒ raise.

    Mirrors the runtime contract: options is the carrier for prompt_template,
    so a node without options can never be a valid LLM interpretation target.
    """
    state = _state_with_node(
        {
            "id": "llm_transform_1",
            "node_type": "transform",
            "plugin": "llm",
        }
    )
    with pytest.raises(ValueError, match="options"):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="llm_transform_1",
            user_term="cool",
            accepted_value="x",
        )


def test_arguments_hash_matches_domain_v2() -> None:
    """Cross-check: the arguments_hash a service writes is consistent with
    INTERPRETATION_HASH_DOMAIN_V2 over the recorded field set.

    Computes the expected hash from the 13-field domain and confirms it
    matches the stored row's arguments_hash after resolve. This guards
    against silent drift between the writer and the closed hash domain.
    """
    # Computed inside an asyncio test wrapper below.


@pytest.mark.asyncio
async def test_15_arguments_hash_matches_domain_v2(service) -> None:
    """The service's arguments_hash matches stable_hash() over INTERPRETATION_HASH_DOMAIN_V2."""
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="A draft of cool",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    resolved, _new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    expected_domain = {
        "session_id": str(session_id),
        "composition_state_id": str(state.id),
        "affected_node_id": "llm_transform_1",
        "tool_call_id": "call_42",
        "user_term": "cool",
        "kind": "vague_term",
        "llm_draft": "A draft of cool",
        "accepted_value": "A draft of cool",
        "actor": "user:alice",
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
    }
    # Sanity: domain dict keys exactly match INTERPRETATION_HASH_DOMAIN_V2.
    assert set(expected_domain.keys()) == INTERPRETATION_HASH_DOMAIN_V2
    assert resolved.arguments_hash == stable_hash(expected_domain)
    assert resolved.hash_domain_version == "v2"


# --------------------------------------------------------------------------- #
# Trigger-error classifier (F-28) — direct UPDATE on a resolved row must
# surface as ValueError, not raw IntegrityError.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resolve_after_resolve_classifies_trigger_message_to_valueerror(service) -> None:
    """Double-resolve via the public method ⇒ ValueError (not IntegrityError).

    The TOCTOU WHERE choice='pending' guard short-circuits before the
    trigger fires in normal use, so this test covers the SELECT-then-raise
    path. Test 5 covers the same behaviour from a different angle (post-
    first-resolve, the second call should produce a domain error).
    """
    # Same shape as test 5 but with a stricter assertion on exception type.
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_42",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="A draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )
    with pytest.raises(ValueError):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            runtime_model_identifier=None,
            runtime_model_version=None,
        )


# --------------------------------------------------------------------------- #
# Phase 5b Task 9 — composer round-trip: resolve must land the resolved
# prompt-template and the hash in NodeSpec.options so the runtime YAML
# carries both. Regression guard against the Task 4 escape where the patch
# helper wrote top-level fields that NodeSpec.from_dict dropped.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resolve_round_trips_through_state_from_record_and_yaml(service) -> None:
    """resolve → state_from_record → generate_yaml lands the resolved template
    and the cross-DB hash on the runtime YAML's options.

    The probe at Phase 5b Task 9 discovered that an earlier shape (top-level
    ``prompt_template`` / ``resolved_prompt_template_hash`` on the node JSON)
    was silently dropped by NodeSpec.from_dict — the runtime YAML still
    contained the unresolved placeholder, which would crash the F-17 gate
    on every interpretation-resolved execution. This test pins the fix:
    both fields must survive the round-trip into ``options``.
    """
    from elspeth.web.composer.yaml_generator import generate_yaml
    from elspeth.web.sessions.converters import state_from_record

    session_id = uuid4()

    # Seed a composition state with a NodeSpec-compatible node shape so
    # ``state_from_record`` reconstructs the LLM transform via NodeSpec.
    nodes = [
        {
            "id": "llm_transform_1",
            "node_type": "transform",
            "plugin": "llm",
            "input": "input",
            "on_success": "out",
            "on_error": "quarantine",
            "options": {
                "prompt_template": "Rate how {{interpretation:cool}} this is.",
                "model": "stub-model",
            },
        }
    ]
    with service._engine.begin() as conn:
        _insert_session(conn, str(session_id))
    state = await _save_composition_state(
        service,
        session_id,
        CompositionStateData(
            nodes=nodes,
            is_valid=True,
            metadata_={"name": "t", "description": "t"},
        ),
        provenance="tool_call",
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_round_trip",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="modern and clear",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.AMENDED,
        amended_value="modern design + clear purpose",
        actor="user:alice",
        runtime_model_identifier="anthropic/claude-opus-4-7",
        runtime_model_version="2026-05-01",
    )

    # NodeSpec view must show the resolved template and the hash inside options.
    cs = state_from_record(new_state)
    assert len(cs.nodes) == 1
    node = cs.nodes[0]
    assert node.id == "llm_transform_1"
    assert "{{interpretation:cool}}" not in node.options["prompt_template"]
    assert "modern design + clear purpose" in node.options["prompt_template"]
    assert node.options["approved_prompt_artifact_hash"] == resolved.approved_prompt_artifact_hash

    # Generated YAML must carry both fields under transforms[0].options.
    yaml_str = generate_yaml(cs)
    assert "prompt_template: Rate how modern design + clear purpose this is." in yaml_str
    assert f"approved_prompt_artifact_hash: {resolved.approved_prompt_artifact_hash}" in yaml_str
    # Negative assertion: the placeholder must not survive into the YAML.
    assert "{{interpretation:cool}}" not in yaml_str


@pytest.mark.asyncio
async def test_resolve_structured_requirement_round_trips_without_authoring_metadata_in_yaml(service) -> None:
    from elspeth.web.composer.yaml_generator import generate_yaml
    from elspeth.web.sessions.converters import state_from_record

    session_id = uuid4()
    state = await _seed_state_with_llm_node(
        service,
        session_id=session_id,
        node=_structured_llm_node(draft="modern and clear"),
    )
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_structured_round_trip",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="modern and clear",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier="anthropic/claude-opus-4-7",
        runtime_model_version="2026-05-01",
    )

    cs = state_from_record(new_state)
    node = cs.nodes[0]
    requirement = node.options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert node.options["prompt_template"] == "Rate modern and clear this is."
    assert node.options["approved_prompt_artifact_hash"] == resolved.approved_prompt_artifact_hash
    assert requirement["status"] == "resolved"
    assert requirement["accepted_value"] == "modern and clear"
    # Requirement-level hash attests the accepted value; the node-level hash
    # (asserted above) carries the full-render anchor the event also records.
    assert requirement["resolved_prompt_template_hash"] == stable_hash("modern and clear")

    yaml_str = generate_yaml(cs)
    assert "prompt_template: Rate modern and clear this is." in yaml_str
    assert PROMPT_TEMPLATE_PARTS_KEY not in yaml_str
    assert INTERPRETATION_REQUIREMENTS_KEY not in yaml_str


# --------------------------------------------------------------------------- #
# Phase 5b Task 11 — orphan-PENDING rehydration (refreshPending contract)
#
# A compose-loop crash between ``create_pending_interpretation_event``
# returning the row and the ToolResult propagating back to the frontend
# leaves an "orphan" PENDING interpretation_events row: written to the
# session DB, but the frontend never received the in-band notification
# that would normally raise the review affordance.
#
# Recovery contract (18a Task 11, spec lines 3053-3091): on session reload
# the frontend calls ``refreshPending``, which hits
# ``GET /api/sessions/{id}/interpretations?status=pending``. That route
# delegates to ``SessionServiceImpl.list_interpretation_events`` with
# ``status='pending'``. This test pins the service-layer contract that the
# orphan row IS visible to that read path.
#
# Scope discipline: per the spec, the optional cleanup job (auto-resolve
# orphans older than 7 days as ``choice='abandoned'``) is deferred to
# Phase 11 — NOT implemented here. The Task 11 backend deliverable is
# narrowly the rehydration test.
#
# Operates under the operator-acknowledged assumption that 18a Task 0
# (empirical LLM gate ≥ 8/10 staging runs emit ``{{interpretation:<term>}}``)
# passes.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_16_refresh_pending_rehydrates_orphan_event_without_in_band_notification(
    service,
) -> None:
    """Spec Task 11 deliverable: a PENDING row the frontend never saw in-band
    is still discoverable via ``list_interpretation_events(status='pending')``.

    Models the orphan scenario: the writer commits the row to the session
    DB; the in-band ToolResult is lost (compose-loop crash, transport drop,
    or session abandonment between write and notification). On reload, the
    frontend's ``refreshPending`` path — i.e. ``list_interpretation_events``
    with ``status='pending'`` — must rediscover the orphan and re-raise the
    review affordance.

    Note on simulation: in unit tests there is no "in-band notification"
    channel to selectively suppress — the writer simply commits the row and
    the test then exercises the read path without any intervening tool-loop
    interaction. That mirrors the orphan scenario faithfully: from the read
    path's perspective, an orphan row is indistinguishable from a fresh
    pending row, which is exactly the contract that allows rehydration to
    work.
    """
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    # Writer commits the PENDING row. In the orphan scenario, the ToolResult
    # that would normally propagate this event to the frontend in-band is
    # lost between this call returning and the next user action. The unit
    # test simulates that by simply not invoking any further frontend-side
    # path before the refresh.
    orphan = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_orphan",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="An orphan-scenario draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    # refreshPending → GET /interpretations?status=pending →
    # list_interpretation_events(status='pending'). Must return the orphan.
    rehydrated = await service.list_interpretation_events(session_id, status="pending")

    assert len(rehydrated) == 1
    record = rehydrated[0]
    assert record.id == orphan.id
    assert record.choice is InterpretationChoice.PENDING
    assert record.interpretation_source is InterpretationSource.USER_APPROVED
    assert record.session_id == session_id
    assert record.composition_state_id == state.id
    assert record.affected_node_id == "llm_transform_1"
    assert record.tool_call_id == "call_orphan"
    assert record.user_term == "cool"
    assert record.kind is InterpretationKind.VAGUE_TERM
    assert record.llm_draft == "An orphan-scenario draft"
    # PENDING invariants: no resolution metadata yet.
    assert record.accepted_value is None
    assert record.resolved_at is None
    assert record.arguments_hash is None
    assert record.hash_domain_version is None


@pytest.mark.asyncio
async def test_17_refresh_pending_is_idempotent_across_repeated_calls(service) -> None:
    """The rehydration path is read-only and stable under repeated reload.

    Refreshing twice without resolving the orphan returns the same row both
    times — no implicit consumption, no side-effects on the DB. This is the
    contract that lets the frontend retry ``refreshPending`` on transient
    network failures without altering the audit state.
    """
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    orphan = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_orphan_idem",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="A draft",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    first = await service.list_interpretation_events(session_id, status="pending")
    second = await service.list_interpretation_events(session_id, status="pending")

    assert [e.id for e in first] == [orphan.id]
    assert [e.id for e in second] == [orphan.id]
    # The two reads must produce equal records (same row, same choice, same
    # resolved_at=None). Equality on the dataclass would suffice; we spot-
    # check the load-bearing fields for clarity.
    assert first[0].id == second[0].id
    assert first[0].choice is second[0].choice is InterpretationChoice.PENDING
    assert first[0].resolved_at is None
    assert second[0].resolved_at is None


@pytest.mark.asyncio
async def test_18_refresh_pending_drops_orphan_after_resolution(service) -> None:
    """Once the rehydrated orphan is resolved, ``status='pending'`` no longer
    returns it — the row remains in the table (audit-honest) but the
    refreshPending read filter excludes resolved rows.

    Pins the post-resolution contract: a session that has worked through an
    orphan does not see it on subsequent reloads, which is what the UX
    requires (the review affordance must come down).
    """
    session_id = uuid4()
    state = await _seed_state_with_llm_node(service, session_id=session_id)

    orphan = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_orphan_resolve",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Draft to be accepted",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    # Rehydrate the orphan, then resolve it.
    before = await service.list_interpretation_events(session_id, status="pending")
    assert [e.id for e in before] == [orphan.id]

    await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=orphan.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        runtime_model_identifier=None,
        runtime_model_version=None,
    )

    # status='pending' no longer surfaces it...
    after_pending = await service.list_interpretation_events(session_id, status="pending")
    assert after_pending == []
    # ...but status='all' still does (audit-honest: the row persists).
    after_all = await service.list_interpretation_events(session_id, status="all")
    assert [e.id for e in after_all] == [orphan.id]
    assert after_all[0].choice is InterpretationChoice.ACCEPTED_AS_DRAFTED


@pytest.mark.asyncio
async def test_19_refresh_pending_isolates_orphans_by_session(service) -> None:
    """An orphan in session A does not leak into session B's refreshPending.

    Models the multi-session reload case: two sessions, each with its own
    orphan row. ``refreshPending`` for session A must return only A's
    orphan; session B's orphan must not be surfaced.

    Closes the would-be regression where a missing
    ``session_id`` predicate on the rehydration read would cross-pollinate
    review affordances between sessions — a privacy and correctness fault.
    """
    session_a = uuid4()
    state_a = await _seed_state_with_llm_node(service, session_id=session_a)
    session_b = uuid4()
    state_b = await _seed_state_with_llm_node(service, session_id=session_b)

    orphan_a = (
        await service.create_pending_interpretation_event(
            session_id=session_a,
            composition_state_id=state_a.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_A",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Draft A",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event
    orphan_b = (
        await service.create_pending_interpretation_event(
            session_id=session_b,
            composition_state_id=state_b.id,
            affected_node_id="llm_transform_1",
            tool_call_id="call_B",
            user_term="cool",
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft="Draft B",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    a_pending = await service.list_interpretation_events(session_a, status="pending")
    b_pending = await service.list_interpretation_events(session_b, status="pending")

    assert [e.id for e in a_pending] == [orphan_a.id]
    assert [e.id for e in b_pending] == [orphan_b.id]


# --------------------------------------------------------------------------- #
# llm_model_choice resolve (regression: unhandled kind raised AssertionError
# -> HTTP 500 once the review became reachable via the tool + DB boundaries).
# --------------------------------------------------------------------------- #


def _model_choice_review_node(
    *,
    node_id: str = "rate_node",
    model: str = "anthropic/claude-haiku-4.5",
) -> dict:
    """LLM node carrying a pending ``llm_model_choice`` requirement.

    Mirrors the state the mutation-time auto-stager produces: ``options.model``
    is set and a pending ``llm_model_choice`` requirement (draft == the model
    identifier) is staged for review.
    """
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
                options={
                    "provider": "openrouter",
                    "model": model,
                    "prompt_template": "Rate how cool {{ row.url }} is.",
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": f"llm_model_choice:{node_id}",
                            "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
                            "user_term": f"llm_model_choice:{node_id}",
                            "status": "pending",
                            "draft": model,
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
        metadata=PipelineMetadata(name="Phase 5b Test", description=""),
        version=1,
    )
    return state.to_dict()["nodes"][0]


@pytest.mark.asyncio
async def test_resolve_llm_model_choice_accepted_as_drafted(service) -> None:
    """accepted_as_drafted stamps the requirement and preserves options.model.

    Pre-fix this raised ``AssertionError('unhandled InterpretationKind ...')``
    (surfaced as HTTP 500) because the resolve dispatch had no LLM_MODEL_CHOICE
    branch.
    """
    session_id = uuid4()
    model = "anthropic/claude-haiku-4.5"
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=_model_choice_review_node(model=model))
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="rate_node",
            tool_call_id="call_mc",
            user_term="llm_model_choice:rate_node",
            kind=InterpretationKind.LLM_MODEL_CHOICE,
            llm_draft=model,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )

    assert resolved.kind is InterpretationKind.LLM_MODEL_CHOICE
    assert resolved.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
    assert resolved.accepted_value == model
    assert resolved.resolved_at is not None

    patched = next(n for n in new_state.nodes if n["id"] == "rate_node")
    assert patched["options"]["model"] == model
    req = next(r for r in patched["options"][INTERPRETATION_REQUIREMENTS_KEY] if r["kind"] == InterpretationKind.LLM_MODEL_CHOICE.value)
    assert req["status"] == "resolved"
    assert req["accepted_value"] == model
    assert req["event_id"] == str(event.id)
    # Read-side drift guard (_validate_model_choice_review) compares this hash
    # to stable_hash(options.model); they must match or execution 404s
    # ("model-choice review hash drifted").
    assert req["resolved_prompt_template_hash"] == stable_hash(model)
    node_spec = next(n for n in state_from_record(new_state).nodes if n.id == "rate_node")
    _validate_model_choice_review(node_spec, model)  # must not raise


@pytest.mark.asyncio
async def test_resolve_llm_model_choice_amended_patches_options_model(service) -> None:
    """amended writes the operator's substituted model into options.model.

    Guards the Tier-1 invariant that the approved model (audit) and the model
    the node will run (pipeline) cannot diverge.
    """
    session_id = uuid4()
    drafted = "anthropic/claude-haiku-4.5"
    chosen = "openai/gpt-5.4-mini"
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=_model_choice_review_node(model=drafted))
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="rate_node",
            tool_call_id="call_mc2",
            user_term="llm_model_choice:rate_node",
            kind=InterpretationKind.LLM_MODEL_CHOICE,
            llm_draft=drafted,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    resolved, new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.AMENDED,
        amended_value=chosen,
        runtime_model_identifier=drafted,
        actor="user:alice",
    )

    assert resolved.kind is InterpretationKind.LLM_MODEL_CHOICE
    assert resolved.accepted_value == chosen
    patched = next(n for n in new_state.nodes if n["id"] == "rate_node")
    assert patched["options"]["model"] == chosen
    # Drift guard must follow the amended model, not the drafted one.
    node_spec = next(n for n in state_from_record(new_state).nodes if n.id == "rate_node")
    _validate_model_choice_review(node_spec, chosen)  # must not raise
    row = await _review_row(service, session_id)
    assert row.detail == f"rate_node — Runtime model at review {drafted} (no version pinned). Amended to {chosen}."


@pytest.mark.asyncio
async def test_resolve_llm_model_choice_rejects_unsafe_amended_model_identifier(service) -> None:
    """Direct service callers cannot bypass accepted-value content validation."""
    session_id = uuid4()
    drafted = "anthropic/claude-haiku-4.5"
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=_model_choice_review_node(model=drafted))
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="rate_node",
            tool_call_id="call_mc_unsafe",
            user_term="llm_model_choice:rate_node",
            kind=InterpretationKind.LLM_MODEL_CHOICE,
            llm_draft=drafted,
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-05-01",
            provider="anthropic",
            composer_skill_hash="a" * 64,
        )
    ).event

    with pytest.raises(ValueError, match="template metacharacters"):
        await service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="openai/{{ model }}",
            actor="user:alice",
        )

    pending = await service.list_interpretation_events(session_id, status="pending")
    assert [record.id for record in pending] == [event.id]


@pytest.mark.asyncio
async def test_create_pending_is_idempotent_for_identical_resurface(service) -> None:
    """An identical re-surface returns the existing pending event, never a twin.

    The resolve path's exactly-one-pending-requirement gate makes duplicate
    pending events for the same (node, kind, user_term, draft) permanently
    unresolvable: the first resolve stamps the requirement, and the twin then
    422s with interpretation_placeholder_unavailable forever
    (elspeth-1fcaec9b63 — reachable by importing the same YAML twice). The
    writer boundary must enforce the invariant for every kind, not just
    pipeline_decision.
    """
    session_id = uuid4()
    model = "anthropic/claude-haiku-4.5"
    state = await _seed_state_with_llm_node(service, session_id=session_id, node=_model_choice_review_node(model=model))
    create_kwargs: dict[str, Any] = {
        "session_id": session_id,
        "composition_state_id": state.id,
        "affected_node_id": "rate_node",
        "user_term": "llm_model_choice:rate_node",
        "kind": InterpretationKind.LLM_MODEL_CHOICE,
        "llm_draft": model,
        "model_identifier": "anthropic/claude-opus-4-7",
        "model_version": "2026-05-01",
        "provider": "anthropic",
        "composer_skill_hash": "a" * 64,
    }
    first = (await service.create_pending_interpretation_event(tool_call_id="call_mc_first", **create_kwargs)).event
    second = (await service.create_pending_interpretation_event(tool_call_id="call_mc_refire", **create_kwargs)).event

    assert second.id == first.id
    pending = await service.list_interpretation_events(session_id, status="pending")
    assert [e.id for e in pending] == [first.id]

    resolved, _new_state = await service.resolve_interpretation_event(
        session_id=session_id,
        event_id=first.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
    )
    assert resolved.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED
    assert await service.list_interpretation_events(session_id, status="pending") == []
